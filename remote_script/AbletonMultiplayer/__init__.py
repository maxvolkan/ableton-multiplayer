# Ableton Multiplayer - Remote Script (runs inside Live, Python 3.11).
# Watches the set through the Live API and talks newline-JSON to the helper app on localhost.
# To app:   {"ops": [...], "set": {key: value}, "info": {key: "Bass › EQ Eight › Freq: 1.2 kHz"}}
#           {"tag": "push"|"digest", "set": {...everything...}, ...}   (reply to {"full": tag})
#           {"missing": ["Serum", ...]}                                (plugins used here but not installed)
# From app: {"ops": [...], "set": {...}}  or  {"full": "push"|"digest"}
import json
import socket
import time

import Live
from _Framework.ControlSurface import ControlSurface

PORT = 39217
VERSION = 6  # app tells the user to restart Ableton when this doesn't match
BIG = 1e6  # time span used to grab "all" notes of a clip
MISSING = object()


def create_instance(c_instance):
    return Multiplayer(c_instance)


def ptr(o):
    return o._live_ptr


def is_plugin(d):
    return 'Plugin' in d.class_name


def dev_kind(d):
    return 'plugin' if is_plugin(d) else ('m4l' if d.class_name.startswith('Mx') else 'native')


def has_chains(d):
    return getattr(d, 'can_have_chains', False)


def all_devices(holder):
    """Every device on a track or chain, including inside racks."""
    for d in holder.devices:
        yield d
        if has_chains(d):
            for ch in d.chains:
                for sub in all_devices(ch):
                    yield sub


# Simpler settings that aren't knobs: the mode (changes which knobs exist!), slicing, warp, gain, markers.
SIMPLER_PROPS = ('playback_mode', 'slicing_playback_mode', 'retrigger', 'voices')
SAMPLE_PROPS = ('gain', 'warping', 'warp_mode', 'slicing_style', 'slicing_sensitivity', 'slicing_beat_division',
                'slicing_region_count', 'start_marker', 'end_marker', 'beats_granulation_resolution',
                'beats_transient_envelope', 'beats_transient_loop_mode', 'complex_pro_formants',
                'complex_pro_envelope', 'texture_flux', 'texture_grain_size', 'tones_grain_size')


def read_props(obj, names):
    out = {}
    for n in names:
        try:
            v = getattr(obj, n)
        except Exception:
            continue
        out[n] = v if isinstance(v, (bool, float)) else int(v)  # Live enums -> int for JSON
    return out


def write_props(obj, vals):
    for n, v in vals.items():
        try:
            cur = getattr(obj, n)
            if cur == v or (not isinstance(cur, (bool, float, int)) and int(cur) == v):
                continue
            values = getattr(type(cur), 'values', None)  # Boost enum: int -> enum member
            setattr(obj, n, values[v] if values else v)
        except Exception:
            pass  # read-only here, or not in this Live version


def caps():
    """Which structure edits this Live version lets a script do (reported to the app for debugging)."""
    out = {}
    for cls, names in (('Track.Track', ('insert_device', 'delete_device')),
                       ('Chain.Chain', ('insert_device', 'delete_device')),
                       ('RackDevice.RackDevice', ('insert_chain', 'delete_chain')),
                       ('Song.Song', ('move_device',)),
                       ('SimplerDevice.SimplerDevice', ('replace_sample',)),
                       ('DrumChain.DrumChain', ('in_note',))):
        mod, name = cls.split('.')
        c = getattr(getattr(Live, mod, None), name, None)
        for n in names:
            out['%s.%s' % (name, n)] = bool(c is not None and hasattr(c, n))
    return out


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
        self._psig = {}       # device -> its knob names, to notice when the knob list changes
        self._reknob = []     # key prefixes of devices whose knob list just changed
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
        self._devices(k, t, where)
        if k[0] != 't' or t.is_foldable:  # group, return and main tracks hold no clips
            return
        for ci, slot in enumerate(t.clip_slots):
            self._slot('%s.c%d' % (k, ci), slot, t, ci)
        self._arrangement(k + '.arr', t)

    def _devices(self, k, holder, where):
        """Devices of a track or rack chain as k.d{i}; inside racks k.d{i}.c{j}.d{i}... all the way down."""
        self._listen(holder, 'devices')
        for di, d in enumerate(holder.devices):
            dk = '%s.d%d' % (k, di)
            dwhere = (lambda d=d: '%s › %s' % (where(), d.name))
            for pi, p in enumerate(d.parameters):  # rack macros are parameters too
                self._param('%s.p%d' % (dk, pi), p, dwhere)
            try:
                self._listen(d, 'parameters')
            except Exception:
                pass
            sig = tuple(p.name for p in d.parameters)
            if self._psig.get(ptr(d), sig) != sig:
                self._reknob.append(dk + '.p')
            self._psig[ptr(d)] = sig
            if d.class_name == 'OriginalSimpler':
                self._simpler(dk + '.smp', d, dwhere)
            if has_chains(d):
                self._listen(d, 'chains')
                for ci, ch in enumerate(d.chains):
                    ck = '%s.c%d' % (dk, ci)
                    cwhere = (lambda ch=ch, dwhere=dwhere: '%s › %s' % (dwhere(), ch.name))
                    for attr in ('mute', 'solo', 'name'):
                        self._prop('%s.%s' % (ck, attr), ch, attr, cwhere, attr.title())
                    mx = ch.mixer_device
                    self._param(ck + '.vol', mx.volume, cwhere)
                    self._param(ck + '.pan', mx.panning, cwhere)
                    for si, snd in enumerate(getattr(mx, 'sends', [])):
                        self._param('%s.s%d' % (ck, si), snd, cwhere)
                    self._devices(ck, ch, cwhere)

    def _simpler(self, key, d, where):
        # [sample file, Simpler settings, sample settings]
        def get():
            smp = d.sample
            return [smp.file_path if smp else None, read_props(d, SIMPLER_PROPS),
                    read_props(smp, SAMPLE_PROPS) if smp else {}]

        def put(v):
            path, dprops, sprops = (v + [{}, {}])[:3] if isinstance(v, list) else (v, {}, {})
            if path and (d.sample is None or d.sample.file_path != path):
                d.replace_sample(path)
            write_props(d, dprops)
            if d.sample is not None:
                write_props(d.sample, sprops)

        def desc():
            v = get()
            mode = {0: 'Classic', 1: 'One-Shot', 2: 'Slice'}.get(v[1].get('playback_mode'), '')
            return '%s › Sample: %s %s' % (where(), (v[0] or 'none').replace('\\', '/').split('/')[-1], mode)
        self._reg[key] = (get, put, desc)
        for obj, names in ((d, ('sample',) + SIMPLER_PROPS), (d.sample, SAMPLE_PROPS)):
            for n in names:
                try:
                    self._listen(obj, n, key)
                except Exception:
                    pass
        try:
            self._listen(d, 'sample')  # new sample object: listen to its settings instead
        except Exception:
            pass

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

    def _structure(self, k, holder, out, objs):
        """Snapshot: Live object -> (key, 'dev'|'chain', [child Live objects])."""
        out[ptr(holder)] = (k, 'dev', [ptr(d) for d in holder.devices])
        objs[ptr(holder)] = holder
        for di, d in enumerate(holder.devices):
            if has_chains(d):
                dk = '%s.d%d' % (k, di)
                out[ptr(d)] = (dk, 'chain', [ptr(c) for c in d.chains], [getattr(c, 'in_note', None) for c in d.chains])
                objs[ptr(d)] = d
                for ci, ch in enumerate(d.chains):
                    self._structure('%s.c%d' % (dk, ci), ch, out, objs)

    def _dev_ops(self, k, i, d, track):
        """Ops that rebuild device d (and, for racks, all its chains and devices) at k, index i."""
        kind = dev_kind(d)
        ops = [{'op': 'dev+', 't': k, 'i': i, 'kind': kind, 'plugin': kind == 'plugin', 'track': track,
                'name': d.class_display_name if kind == 'native' else d.name}]
        if has_chains(d):
            for ci, ch in enumerate(d.chains):
                ops += self._chain_ops('%s.d%d' % (k, i), ci, ch)
        return ops

    def _chain_ops(self, dk, i, ch):
        ops = [{'op': 'chain+', 't': dk, 'i': i, 'note': getattr(ch, 'in_note', None)}]
        for j, sub in enumerate(ch.devices):
            ops += self._dev_ops('%s.c%d' % (dk, i), j, sub, '')
        return ops

    def _track_name(self, k):
        try:
            return self._trk(k.split('.')[0]).name
        except Exception:
            return ''

    def _obj(self, key):
        """'t1' -> track, 't1.d0' -> its first device, 't1.d0.c2' -> that rack's third chain, and so on."""
        parts = key.split('.')
        obj = self._trk(parts[0])
        for part in parts[1:]:
            obj = (obj.devices if part[0] == 'd' else obj.chains)[int(part[1:])]
        return obj

    def _playhead(self, s):
        """s.pos: where the playhead is. Sent when you click somewhere (stopped or playing) and with play/stop,
        never for normal playback ticking forward or a loop wrapping around."""
        def put(v):
            self._pos_last = (v, time.time())  # so our own listener doesn't take this as a click and echo it
            if abs(s.current_song_time - v) > 0.05:
                s.current_song_time = v

        def moved():
            t, now = s.current_song_time, time.time()
            last, then = getattr(self, '_pos_last', (t, now))
            self._pos_last = (t, now)
            if s.is_playing:
                expect = last + (now - then) * s.tempo / 60.0
                if abs(t - expect) < 0.5 or (s.loop and abs(t - s.loop_start) < 0.5):
                    return  # just playing along, or looping
            self._out.add('s.pos')
        self._reg['s.pos'] = (lambda: round(s.current_song_time, 3), put,
                              lambda: 'Song › Playhead: bar %d' % (int(s.current_song_time // 4) + 1))
        s.add_current_song_time_listener(moved)
        self._listeners.append((s.remove_current_song_time_listener, moved))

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
        self._playhead(s)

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
        new_d, objs = {}, {}
        for k, t in zip(keys, all_t):
            self._structure(k, t, new_d, objs)
        ops, fresh = [], []
        if self._snap and push:
            old_t, old_d = self._snap
            if old_t and not set(old_t) & set(new_t):  # a whole new set got loaded, not an edit
                self.log_message('AbletonMultiplayer: new set loaded, not syncing its structure')
            else:
                if old_t != new_t:
                    gone = [i for i, p in enumerate(old_t) if p not in new_t]
                    ops += [{'op': 'track-', 'i': i} for i in reversed(gone)]
                    for i, p in enumerate(new_t):
                        if p not in old_t:  # new track, and whatever it came with (dragged-in instrument...)
                            ops.append({'op': 'track+', 'i': i, 'midi': tracks[i].has_midi_input})
                            for j, d in enumerate(tracks[i].devices):
                                ops += self._dev_ops('t%d' % i, j, d, tracks[i].name)
                            fresh.append('t%d.' % i)
                for cp, (k, kind, kids) in [(c, v[:3]) for c, v in new_d.items()]:
                    if cp not in old_d or old_d[cp][2] == kids:
                        continue  # brand-new containers ride along with their parent's ops
                    holder, okids = objs[cp], old_d[cp][2]
                    notes = old_d[cp][3] if len(old_d[cp]) > 3 else [None] * len(okids)
                    ops += [{'op': 'dev-' if kind == 'dev' else 'chain-', 't': k, 'i': i, 'note': notes[i]}
                            for i in reversed(range(len(okids))) if okids[i] not in kids]
                    for i, p in enumerate(kids):
                        if p in okids:
                            continue
                        if kind == 'dev':
                            ops += self._dev_ops(k, i, holder.devices[i], self._track_name(k))
                            fresh.append('%s.d%d.' % (k, i))
                        else:
                            ops += self._chain_ops(k, i, holder.chains[i])
                            fresh.append('%s.c%d.' % (k, i))
        if push:
            fresh += self._reknob  # our device swapped its knobs (e.g. Simpler mode): send the new ones
        self._reknob = []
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

    def _device_items(self):
        """Max for Live and native devices by name (top of each browser category, not every preset)."""
        if getattr(self, '_devs', None) is None:
            self._devs = {}
            b = Live.Application.get_application().browser
            stack = [(it, 0) for root in (b.max_for_live, b.audio_effects, b.instruments, b.midi_effects)
                     for it in root.children]
            while stack:
                it, depth = stack.pop()
                if it.is_loadable:
                    self._devs.setdefault(it.name.rsplit('.amxd', 1)[0], it)
                if it.is_folder and depth < 2:
                    stack.extend((c, depth + 1) for c in it.children)
        return self._devs

    def _load_device(self, holder, name, i, kind):
        it = (self._plugin_items() if kind == 'plugin' else self._device_items()).get(name)
        if it is None:
            raise Exception('%s is not installed here' % name)
        track = holder
        while not isinstance(track, Live.Track.Track):
            track = track.canonical_parent
        s = self.song()
        prev = s.view.selected_track
        before = set(ptr(d) for d in all_devices(track))
        s.view.selected_track = track
        Live.Application.get_application().browser.load_item(it)
        s.view.selected_track = prev
        new = [d for d in all_devices(track) if ptr(d) not in before]
        if not new:
            raise Exception('Live did not load %s' % name)
        here = [ptr(d) for d in holder.devices]
        if ptr(new[0]) not in here or here.index(ptr(new[0])) != i:
            s.move_device(new[0], holder, i)  # loads land on the track; put it in the right rack chain/slot

    # ---------- applying the friend's changes ----------
    def _op(self, op):
        s = self.song()
        kind = op['op']
        if kind == 'track+':
            (s.create_midi_track if op['midi'] else s.create_audio_track)(op['i'])
        elif kind == 'track-':
            s.delete_track(op['i'])
        elif kind == 'dev+':
            holder = self._obj(op['t'])
            dk = op.get('kind') or ('plugin' if op.get('plugin') else 'native')
            if dk == 'native':
                try:
                    holder.insert_device(op['name'], op['i'])
                    return
                except Exception:
                    pass  # older Live or a chain that can't: fall back to the browser
            self._load_device(holder, op['name'], op['i'], dk)
        elif kind == 'dev-':
            self._obj(op['t']).delete_device(op['i'])
        elif kind == 'chain+':
            rack = self._obj(op['t'])
            rack.insert_chain(op['i'])
            if op.get('note') is not None:
                rack.chains[op['i']].in_note = op['note']  # drum pad
        elif kind == 'chain-':
            rack = self._obj(op['t'])
            if hasattr(rack, 'delete_chain'):
                rack.delete_chain(op['i'])
            elif op.get('note') is not None and hasattr(rack, 'drum_pads'):
                rack.drum_pads[op['note']].delete_all_chains()  # Live has no delete_chain: clear the pad
            else:
                raise Exception("Live can't remove rack chains from a script; remove it on both computers")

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
        vals = msg.get('set', {})
        first = [k for k in vals if k.endswith('.smp') or k == 's.pos']  # playhead before play
        for batch in (first, [k for k in vals if not k.endswith('.smp')]):
            for k in batch:
                r = self._reg.get(k)
                if not r:
                    continue
                try:
                    r[1](vals[k])
                    self._known[k] = r[0]()
                except Exception as e:
                    self.log_message('AbletonMultiplayer set %s failed: %r' % (k, e))
            if batch is first and any(k.endswith('.smp') for k in first):
                self._rebuild(False)  # Simpler mode may have swapped its knobs; keys must point at the new ones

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
                self._send({'hello': VERSION, 'caps': caps()})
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
        if 's.play' in vals and 's.pos' in self._reg:
            vals['s.pos'] = self._known['s.pos'] = self._reg['s.pos'][0]()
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
