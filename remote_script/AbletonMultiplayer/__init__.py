# Ableton Multiplayer - Remote Script (runs inside Live, Python 3.11).
# Watches the set through the Live API and talks newline-JSON to the helper app on localhost.
# To app:   {"ops": [...], "set": {key: value}, "info": {key: "Bass › EQ Eight › Freq: 1.2 kHz"}}
#           {"tag": "push"|"digest", "set": {...everything...}, ...}   (reply to {"full": tag})
#           {"missing": ["Serum", ...]}                                (plugins used here but not installed)
# From app: {"ops": [...], "set": {...}}  or  {"full": "push"|"digest"}
import json
import socket

import Live
from _Framework.ControlSurface import ControlSurface

PORT = 39217
VERSION = 3  # app tells the user to restart Ableton when this doesn't match
BIG = 1e6  # time span used to grab "all" notes of a clip
MISSING = object()


def create_instance(c_instance):
    return Multiplayer(c_instance)


def ptr(o):
    return o._live_ptr


def is_plugin(d):
    return 'Plugin' in d.class_name


def note_list(clip):
    ns = clip.get_notes_extended(0, 128, 0.0, BIG)
    return sorted([n.pitch, n.start_time, n.duration, n.velocity, n.mute] for n in ns)


def set_notes(clip, notes):
    if note_list(clip) == sorted(notes):
        return
    clip.remove_notes_extended(0, 128, 0.0, BIG)
    spec = Live.Clip.MidiNoteSpecification
    clip.add_new_notes(tuple(spec(pitch=int(p), start_time=s, duration=d, velocity=v, mute=bool(m))
                             for p, s, d, v, m in notes))


def clip_file(c):
    return None if c.is_midi_clip else c.file_path


def clip_notes(c):
    return note_list(c) if c.is_midi_clip else None


def fmt(v):
    if isinstance(v, bool):
        return 'on' if v else 'off'
    if isinstance(v, float):
        return '%g' % round(v, 2)
    return str(v)


class Multiplayer(ControlSurface):
    def __init__(self, c_instance):
        ControlSurface.__init__(self, c_instance)
        self._sock = None
        self._rbuf = b''
        self._wbuf = b''
        self._retry = 0
        self._reg = {}        # key -> (getter, setter, describe)
        self._ranges = {}     # param key -> [min, max]
        self._listeners = []  # (remove_fn, fn)
        self._known = {}      # key -> last value sent/applied: kills echoes and no-op sends
        self._out = set()     # keys touched since last tick
        self._ops = []
        self._snap = None
        self._dirty = True
        self._started = False
        self._plugins = None  # name -> browser item, filled on first use
        self.log_message('AbletonMultiplayer loaded')

    # ---------- Live plumbing ----------
    def _mark(self):
        self._dirty = True

    def _listen(self, obj, prop, key=None):
        fn = self._mark if key is None else (lambda: self._out.add(key))
        getattr(obj, 'add_%s_listener' % prop)(fn)
        self._listeners.append((getattr(obj, 'remove_%s_listener' % prop), fn))

    def _prop(self, key, obj, attr, where, label):
        self._reg[key] = (lambda: getattr(obj, attr), lambda v: setattr(obj, attr, v),
                          lambda: '%s › %s: %s' % (where(), label, fmt(getattr(obj, attr))))
        self._listen(obj, attr, key)

    def _param(self, key, p, where):
        def put(v):
            if v[0] == p.name:  # guards against the two sets having drifted apart
                p.value = max(p.min, min(p.max, v[1]))
        self._reg[key] = (lambda: [p.name, p.value], put,
                          lambda: '%s › %s: %s' % (where(), p.name, p.str_for_value(p.value)))
        self._ranges[key] = [p.min, p.max]
        self._listen(p, 'value', key)

    def _track(self, k, t):
        where = (lambda: 'Main') if k == 'm' else (lambda: t.name)
        if k != 'm':
            for attr in ('mute', 'solo', 'name'):
                self._prop('%s.%s' % (k, attr), t, attr, where, attr.title())
        mx = t.mixer_device
        self._param(k + '.vol', mx.volume, where)
        self._param(k + '.pan', mx.panning, where)
        for i, snd in enumerate(mx.sends):
            self._param('%s.s%d' % (k, i), snd, where)
        self._listen(t, 'devices')
        for di, d in enumerate(t.devices):
            dwhere = (lambda d=d: '%s › %s' % (where(), d.name))
            for pi, p in enumerate(d.parameters):
                self._param('%s.d%d.p%d' % (k, di, pi), p, dwhere)
        if k[0] != 't' or t.is_foldable:  # group, return and main tracks hold no clips
            return
        for ci, slot in enumerate(t.clip_slots):
            self._slot('%s.c%d' % (k, ci), slot, t, ci)
        self._arrangement(k + '.arr', t)

    def _slot(self, key, slot, t, ci):
        def get():
            if not slot.has_clip:
                return None
            c = slot.clip
            return [c.length, clip_file(c), clip_notes(c)]

        def put(v):
            if v is None:
                if slot.has_clip:
                    slot.delete_clip()
                return
            if not slot.has_clip:
                if v[1]:
                    slot.create_audio_clip(v[1])
                else:
                    slot.create_clip(v[0])
            if v[2] is not None and slot.clip.is_midi_clip:
                set_notes(slot.clip, v[2])

        def desc():
            v = get()
            what = 'empty' if v is None else ('%d notes' % len(v[2]) if v[2] is not None else 'audio clip')
            return '%s › Clip %d: %s' % (t.name, ci + 1, what)

        self._reg[key] = (get, put, desc)
        self._listen(slot, 'has_clip', key)
        self._listen(slot, 'has_clip')
        if slot.has_clip and slot.clip.is_midi_clip:
            self._listen(slot.clip, 'notes', key)

    def _arrangement(self, key, t):
        # Whole track's arrangement as one value: [[start, length, file, notes], ...]
        def ident(start, length, f):
            return (start, f) if f else (start, length)

        def get():
            return sorted([c.start_time, c.length, clip_file(c), clip_notes(c)] for c in t.arrangement_clips)

        def put(v):
            want = {ident(*c[:3]): c for c in v}
            have = {}
            for c in list(t.arrangement_clips):
                i = ident(c.start_time, c.length, clip_file(c))
                if i in want:
                    have[i] = c
                else:
                    t.delete_clip(c)
            for i, (start, length, f, notes) in want.items():
                if i not in have:
                    t.create_audio_clip(f, start) if f else t.create_midi_clip(start, length)
            for c in t.arrangement_clips:
                w = want.get(ident(c.start_time, c.length, clip_file(c)))
                if w and w[3] is not None:
                    set_notes(c, w[3])

        self._reg[key] = (get, put, lambda: '%s › Arrangement: %d clips' % (t.name, len(t.arrangement_clips)))
        self._listen(t, 'arrangement_clips', key)
        self._listen(t, 'arrangement_clips')
        for c in t.arrangement_clips:
            self._listen(c, 'start_time', key)
            if c.is_midi_clip:
                self._listen(c, 'notes', key)

    def _trk(self, k):
        s = self.song()
        if k == 'm':
            return s.master_track
        return (s.tracks if k[0] == 't' else s.return_tracks)[int(k[1:])]

    def _rebuild(self, push):
        for rm, fn in self._listeners:
            try:
                rm(fn)
            except Exception:
                pass
        self._listeners = []
        self._reg = {}
        self._ranges = {}
        self._dirty = False
        s = self.song()
        song = lambda: 'Song'
        self._listen(s, 'tracks')
        self._listen(s, 'return_tracks')
        self._prop('s.tempo', s, 'tempo', song, 'Tempo')
        self._prop('s.play', s, 'is_playing', song, 'Playing')

        def sel():
            v = s.view
            p = v.selected_parameter
            out = v.selected_track.name
            if p is not None:
                out += ' › %s: %s' % (getattr(p.canonical_parent, 'name', 'Mixer'), p.name)
            return out
        self._reg['v.sel'] = (sel, lambda v: None, sel)
        self._listen(s.view, 'selected_track', 'v.sel')
        self._listen(s.view, 'selected_parameter', 'v.sel')

        tracks = list(s.tracks)
        all_t = tracks + list(s.return_tracks) + [s.master_track]
        keys = (['t%d' % i for i in range(len(tracks))] +
                ['r%d' % i for i in range(len(s.return_tracks))] + ['m'])
        for k, t in zip(keys, all_t):
            try:
                self._track(k, t)
            except Exception as e:  # one odd track must not stop the rest from syncing
                self.log_message('AbletonMultiplayer: skipping parts of %s: %r' % (k, e))

        new_t = [ptr(t) for t in tracks]
        new_d = dict((ptr(t), [ptr(d) for d in t.devices]) for t in all_t)
        ops, fresh = [], []
        if self._snap and push:
            old_t, old_d = self._snap
            if old_t != new_t:
                gone = [i for i, p in enumerate(old_t) if p not in new_t]
                ops += [{'op': 'track-', 'i': i} for i in reversed(gone)]
                ops += [{'op': 'track+', 'i': i, 'midi': tracks[i].has_midi_input}
                        for i, p in enumerate(new_t) if p not in old_t]
            for k, t in zip(keys, all_t):
                od, nd = old_d.get(ptr(t), []), new_d[ptr(t)]
                if od == nd:
                    continue
                ops += [{'op': 'dev-', 't': k, 'i': i} for i in reversed(range(len(od))) if od[i] not in nd]
                for i, p in enumerate(nd):
                    if p not in od:
                        d = t.devices[i]
                        ops.append({'op': 'dev+', 't': k, 'i': i, 'plugin': is_plugin(d),
                                    'name': d.name if is_plugin(d) else d.class_display_name,
                                    'track': t.name})
                        fresh.append('%s.d%d.' % (k, i))
            if len(ops) > 8:  # ponytail: a whole new set got loaded, not an edit; don't nuke the friend's set
                self.log_message('AbletonMultiplayer: big structure jump, not syncing it')
                ops, fresh = [], []
        if not self._snap or self._snap[0] != new_t:
            self._known = {}  # track indexes shifted, old keys mean nothing now
        self._snap = (new_t, new_d)
        self._ops += ops
        for k, r in self._reg.items():
            if any(k.startswith(f) for f in fresh):
                self._known.pop(k, None)
                self._out.add(k)  # new device: send all its knob values
            elif k not in self._known:
                try:
                    self._known[k] = r[0]()
                except Exception:
                    pass

    # ---------- plugins ----------
    def _plugin_items(self):
        if self._plugins is None:
            self._plugins = {}
            stack = list(Live.Application.get_application().browser.plugins.children)
            while stack:
                it = stack.pop()
                if it.is_loadable:
                    self._plugins.setdefault(it.name, it)
                if it.is_folder:
                    stack.extend(it.children)
        return self._plugins

    def _report_missing(self):
        try:
            s = self.song()
            have = self._plugin_items()
            used = set(d.name for t in list(s.tracks) + list(s.return_tracks) + [s.master_track]
                       for d in t.devices if is_plugin(d))
            self._send({'missing': sorted(n for n in used if n not in have)})
        except Exception as e:
            self.log_message('AbletonMultiplayer plugin scan failed: %r' % e)

    def _load_plugin(self, t, name, i):
        it = self._plugin_items().get(name)
        if it is None:
            raise Exception('plugin %s is not installed here' % name)
        s = self.song()
        prev = s.view.selected_track
        before = [ptr(d) for d in t.devices]
        s.view.selected_track = t
        Live.Application.get_application().browser.load_item(it)
        s.view.selected_track = prev
        new = [d for d in t.devices if ptr(d) not in before]
        if new and list(t.devices).index(new[0]) != i:
            s.move_device(new[0], t, i)

    # ---------- applying the friend's changes ----------
    def _op(self, op):
        s = self.song()
        kind = op['op']
        if kind == 'track+':
            (s.create_midi_track if op['midi'] else s.create_audio_track)(op['i'])
        elif kind == 'track-':
            s.delete_track(op['i'])
        elif kind == 'dev+':
            t = self._trk(op['t'])
            if op.get('plugin'):
                self._load_plugin(t, op['name'], op['i'])
            else:
                t.insert_device(op['name'], op['i'])  # native Live devices
        elif kind == 'dev-':
            self._trk(op['t']).delete_device(op['i'])

    def _apply(self, msg):
        if msg.get('full'):
            push = msg['full'] == 'push'
            vals, info = {}, {}
            for k, (g, _, d) in self._reg.items():
                try:
                    vals[k] = g()
                    if push:
                        info[k] = d()
                except Exception:
                    pass
            self._send({'tag': msg['full'], 'ops': [], 'set': vals, 'info': info,
                        'ranges': self._ranges if push else {}})
            return
        for op in msg.get('ops', []):
            try:
                self._op(op)
            except Exception as e:
                self.log_message('AbletonMultiplayer op %r failed: %r' % (op, e))
                self._send({'failed': '%s: %s' % (op.get('name', op['op']), e)})
        if msg.get('ops'):
            self._rebuild(False)
        for k, v in msg.get('set', {}).items():
            r = self._reg.get(k)
            if not r:
                continue
            try:
                r[1](v)
                self._known[k] = r[0]()
            except Exception as e:
                self.log_message('AbletonMultiplayer set %s failed: %r' % (k, e))

    # ---------- socket to helper app ----------
    def _send(self, msg):
        if self._sock:
            self._wbuf += (json.dumps(msg) + '\n').encode()

    def _drop(self):
        try:
            self._sock.close()
        except Exception:
            pass
        self._sock, self._rbuf, self._wbuf = None, b'', b''

    def _io(self):
        if not self._sock:
            self._retry -= 1
            if self._retry > 0:
                return []
            self._retry = 20  # ~2s at the 100ms display tick
            try:
                s = socket.create_connection(('127.0.0.1', PORT), timeout=0.05)
                s.setblocking(False)
                self._sock = s
                self.log_message('AbletonMultiplayer: connected to helper app')
                self._send({'hello': VERSION})
                self._report_missing()
            except Exception:
                return []
        msgs = []
        try:
            while True:
                chunk = self._sock.recv(65536)
                if not chunk:
                    self._drop()
                    return msgs
                self._rbuf += chunk
        except (BlockingIOError, socket.timeout):
            pass
        except Exception:
            self._drop()
            return msgs
        *lines, self._rbuf = self._rbuf.split(b'\n')
        for line in lines:
            if line.strip():
                msgs.append(json.loads(line))
        return msgs

    def _flush_socket(self):
        if self._sock and self._wbuf:
            try:
                n = self._sock.send(self._wbuf)
                self._wbuf = self._wbuf[n:]
            except BlockingIOError:
                pass
            except Exception:
                self._drop()

    # ---------- main loop (Live calls this every ~100ms) ----------
    def update_display(self):
        ControlSurface.update_display(self)
        try:
            self._tick()
        except Exception as e:
            self.log_message('AbletonMultiplayer tick error: %r' % e)

    def _tick(self):
        if self._dirty:
            self._rebuild(push=self._started)
            self._started = True
        for msg in self._io():
            self._apply(msg)
        vals, info = {}, {}
        for k in self._out:
            r = self._reg.get(k)
            if not r:
                continue
            try:
                v = r[0]()
            except Exception:
                continue
            if self._known.get(k, MISSING) != v:
                self._known[k] = v
                vals[k] = v
                try:
                    info[k] = r[2]()
                except Exception:
                    pass
        self._out.clear()
        if vals or self._ops:
            self._send({'ops': self._ops, 'set': vals, 'info': info})
            self._ops = []
        self._flush_socket()

    def disconnect(self):
        for rm, fn in self._listeners:
            try:
                rm(fn)
            except Exception:
                pass
        if self._sock:
            self._drop()
        ControlSurface.disconnect(self)
