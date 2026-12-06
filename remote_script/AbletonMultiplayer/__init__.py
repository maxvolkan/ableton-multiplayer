# Ableton Multiplayer - Remote Script (runs inside Live, Python 3.11).
# Watches the set through the Live API and talks newline-JSON to the helper app on localhost.
# To app:   {"ops": [...], "set": {key: value}, "info": {key: "Bass › EQ Eight › Freq: 1.2 kHz"}}
#           {"tag": "push"|"digest", "set": {...everything...}, ...}   (reply to {"full": tag})
#           {"missing": ["Serum", ...]}                                (plugins used here but not installed)
# From app: {"ops": [...], "set": {...}}  or  {"full": "push"|"digest"}
import json
import socket
import re
import time

import Live
from _Framework.ControlSurface import ControlSurface

PORT = 39217
VERSION = 15  # app tells the user to restart Ableton when this doesn't match
BIG = 1e6  # time span used to grab "all" notes of a clip
MISSING = object()
NOT_HERE = ' (not installed)'  # placeholder rack standing in for a friend's plugin we don't have
PLACEHOLDER = {1: 'Instrument Rack', 2: 'Audio Effect Rack', 4: 'MIDI Effect Rack'}
BOUNCE_TAG = ' [bounce]'  # a bounced track is named '<source> [bounce]' and sits right under its source


def bare(name):
    """A track name without Live's automatic number ('5-Bass', '6 Bass' -> 'Bass'): it changes with position."""
    return re.sub(r'^\d+[- ]', '', name)


def bounce_of(t, src):
    return t.name.endswith(BOUNCE_TAG) and bare(t.name[:-len(BOUNCE_TAG)]) == bare(src.name)


def create_instance(c_instance):
    return Multiplayer(c_instance)


def ptr(o):
    return o._live_ptr


def is_plugin(d):
    return 'Plugin' in d.class_name


def driven(p):
    """True while something other than a person sets this knob: its automation is playing, or a rack macro /
    Max for Live modulator (LFO, Envelope Follower) controls it (Live greys it out)."""
    try:
        return int(p.automation_state) == 1 or not p.is_enabled
    except Exception:
        return False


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
    for mod, name in (('Track', 'Track'), ('Clip', 'Clip'), ('DeviceParameter', 'DeviceParameter'),
                      ('Song', 'Song'), ('Clip', 'AutomationEnvelope')):
        c = getattr(getattr(Live, mod, None), name, None)
        out['api.' + name] = sorted(n for n in dir(c) if any(w in n.lower() for w in (
            'autom', 'envel', 'freez', 'bounce', 'flatten', 'event', 'step'))) if c is not None else None
    return out


def note_list(clip):
    ns = clip.get_notes_extended(0, 128, 0.0, BIG)
    # rounded: Live stores times as binary floats, and a note re-created on the other side can differ in the last digit
    return sorted([n.pitch, round(n.start_time, 4), round(n.duration, 4), round(n.velocity, 2), n.mute] for n in ns)


def set_notes(clip, notes):
    if note_list(clip) == sorted([p, round(s, 4), round(d, 4), round(v, 2), m] for p, s, d, v, m in notes):
        return
    clip.remove_notes_extended(0, 128, 0.0, BIG)
    spec = Live.Clip.MidiNoteSpecification
    clip.add_new_notes(tuple(spec(pitch=int(p), start_time=s, duration=d, velocity=v, mute=bool(m))
                             for p, s, d, v, m in notes))


def clip_file(c):
    return None if c.is_midi_clip else c.file_path


def clip_notes(c):
    return note_list(c) if c.is_midi_clip else None


# Audio clip settings that live in the clip, not the file: a clip re-created on the other side starts at Live's defaults.
CLIP_AUDIO = ('warping', 'warp_mode', 'gain', 'pitch_coarse', 'pitch_fine')


def clip_audio(c):
    if c.is_midi_clip:
        return None
    return [round(v, 4) if isinstance(v, float) else v for v in (getattr(c, p) for p in CLIP_AUDIO)]


def set_audio(c, vals):
    if not vals or c.is_midi_clip:
        return
    for p, v in zip(CLIP_AUDIO, vals):
        try:
            if getattr(c, p) != v and not (isinstance(v, float) and abs(getattr(c, p) - v) < 1e-4):
                setattr(c, p, v)
        except Exception:
            pass  # e.g. a warp mode this Live version doesn't have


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
        self._tnames = {}
        self._dirty = True
        self._started = False
        self._plugins = None  # name -> browser item, filled on first use
        self._mapped, self._automated = set(), set()  # knob keys known to be mapped / automated (announced once)
        self._psig = {}       # device -> its knob names, to notice when the knob list changes
        self._bounce = None   # a bounce in progress
        self._bounce_srcs = set()
        self._paired = set()  # bounce tracks whose mutes we've set up here
        self._held = set()    # arrangement keys held back while a bounce records (files still being written)
        self._flush_at = 0
        self._n = 0
        self._reknob = []     # key prefixes of devices whose knob list just changed
        self.log_message('AbletonMultiplayer loaded')

    # ---------- Live plumbing ----------
    def _mark(self):
        self._dirty = True

    def _listen(self, obj, prop, key=None):
        fn = self._mark if key is None else (lambda: self._out.add(key))
        getattr(obj, 'add_%s_listener' % prop)(fn)
        self._listeners.append((getattr(obj, 'remove_%s_listener' % prop), fn))

    def _listen_audio(self, c, key):
        for p in CLIP_AUDIO:
            try:
                self._listen(c, p, key)
            except AttributeError:
                pass  # no listener for it in this Live version: still synced with the clip's other changes

    def _driven(self, key):
        p = self._params.get(key)
        return p is not None and driven(p)

    def _prop(self, key, obj, attr, where, label):
        def put(v):
            if attr == 'name' and re.sub(r'^\d+[- ]', '', str(getattr(obj, attr))) == re.sub(r'^\d+[- ]', '', str(v)):
                return  # '5-Bass' vs '6-Bass': Live numbers tracks by position; renaming would freeze the number
            setattr(obj, attr, v)
        self._reg[key] = (lambda: getattr(obj, attr), put,
                          lambda: '%s › %s: %s' % (where(), label, fmt(getattr(obj, attr))))
        self._listen(obj, attr, key)

    def _param(self, key, p, where):
        def put(v):
            q = p
            if v[0] != p.name:  # other Live version orders this device's knobs differently: find it by name
                sibs = getattr(getattr(p, 'canonical_parent', None), 'parameters', ())
                q = next((x for x in sibs if x.name == v[0]), None)
            if q is not None and not driven(q):  # setting it would switch my automation off / fight my macro
                q.value = max(q.min, min(q.max, v[1]))

        def changed():
            if driven(p):  # automation playing or a macro/LFO moving it: not a person's edit
                self._newly_driven(key, p, where)
            else:
                if key in self._mapped:
                    self._mapped.discard(key)
                    self._send({'mapped': '%s › %s: unmapped' % (where(), p.name)})
                self._out.add(key)
        if driven(p):  # mapped/automated before we looked: nothing to announce
            (self._automated if p.is_enabled else self._mapped).add(key)
        self._params[key] = p
        self._reg[key] = (lambda: [p.name, p.value], put,
                          lambda: '%s › %s: %s' % (where(), p.name, p.str_for_value(p.value)))
        self._ranges[key] = [p.min, p.max]
        p.add_value_listener(changed)
        self._listeners.append((p.remove_value_listener, changed))

    def _newly_driven(self, key, p, where):
        """Mappings and automation can't sync live (they arrive with a save): say when one is made."""
        try:
            mapped = not p.is_enabled
        except Exception:
            return
        if mapped and key not in self._mapped:
            self._mapped.add(key)
            self._send({'mapped': '%s › %s: mapped to a macro or LFO' % (where(), p.name)})
        elif not mapped and key not in self._automated:
            self._automated.add(key)
            self._send({'mapped': '%s › %s: automated' % (where(), p.name)})

    def _track(self, k, t):
        where = (lambda: 'Main') if k == 'm' else (lambda: t.name)
        if k != 'm':
            for attr in ('mute', 'solo', 'name'):
                if attr == 'mute' and k[0] == 't' and (t.name.endswith(BOUNCE_TAG) or bare(t.name) in self._bounce_srcs):
                    continue  # bounced track or its source: each computer mutes the one it can't/needn't play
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
            return [c.length, clip_file(c), clip_notes(c), clip_audio(c)]

        def put(v):
            if v is None:
                if slot.has_clip:
                    slot.delete_clip()
                return
            if slot.has_clip:  # a different clip took this slot (MIDI <-> audio, other sample): replace it
                c = slot.clip
                if c.is_midi_clip != (not v[1]) or (v[1] and clip_file(c) != v[1]):
                    slot.delete_clip()
            if not slot.has_clip:
                if v[1]:
                    slot.create_audio_clip(v[1])
                else:
                    slot.create_clip(v[0])
            c = slot.clip
            if c.is_midi_clip and abs(c.length - v[0]) > 1e-3:
                c.loop_end = c.loop_start + v[0]  # its loop got longer/shorter
            if v[2] is not None and c.is_midi_clip:
                set_notes(c, v[2])
            set_audio(c, v[3] if len(v) > 3 else None)

        def desc():
            v = get()
            what = 'empty' if v is None else ('%d notes' % len(v[2]) if v[2] is not None else 'audio clip')
            return '%s › Clip %d: %s' % (t.name, ci + 1, what)

        self._reg[key] = (get, put, desc)
        self._listen(slot, 'has_clip', key)
        self._listen(slot, 'has_clip')
        if slot.has_clip and slot.clip.is_midi_clip:
            self._listen(slot.clip, 'notes', key)
            self._listen(slot.clip, 'loop_end', key)
        elif slot.has_clip:
            self._listen_audio(slot.clip, key)

    def _arrangement(self, key, t):
        # Whole track's arrangement as one value: [[start, length, file, notes], ...]
        def ident(start, length, f):  # rounded: a clip Live re-creates can be off in the last digit
            return (round(start, 3), f) if f else (round(start, 3), round(length, 3))

        def get():
            return sorted([c.start_time, c.length, clip_file(c), clip_notes(c), clip_audio(c)]
                          for c in t.arrangement_clips)

        def put(v):
            want = {ident(*c[:3]): c for c in v}
            have = {}
            for c in list(t.arrangement_clips):
                i = ident(c.start_time, c.length, clip_file(c))
                if i in want:
                    have[i] = c
                else:
                    t.delete_clip(c)
            for i, w in want.items():
                if i not in have:
                    t.create_audio_clip(w[2], w[0]) if w[2] else t.create_midi_clip(w[0], w[1])
            for c in t.arrangement_clips:
                w = want.get(ident(c.start_time, c.length, clip_file(c)))
                if w and w[3] is not None:
                    set_notes(c, w[3])
                if w and len(w) > 4:
                    set_audio(c, w[4])

        self._reg[key] = (get, put, lambda: '%s › Arrangement: %d clips' % (t.name, len(t.arrangement_clips)))
        self._listen(t, 'arrangement_clips', key)
        self._listen(t, 'arrangement_clips')
        for c in t.arrangement_clips:
            self._listen(c, 'start_time', key)
            if c.is_midi_clip:
                self._listen(c, 'notes', key)
            else:
                self._listen_audio(c, key)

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
                'name': d.class_display_name if kind == 'native' else d.name, 'dtype': int(d.type)}]
        if has_chains(d):
            for ci, ch in enumerate(d.chains):
                ops += self._chain_ops('%s.d%d' % (k, i), ci, ch)
        return ops

    def _chain_ops(self, dk, i, ch):
        ops = [{'op': 'chain+', 't': dk, 'i': i, 'note': getattr(ch, 'in_note', None)}]
        for j, sub in enumerate(ch.devices):
            ops += self._dev_ops('%s.c%d' % (dk, i), j, sub, '')
        return ops

    def _skip_prefixes(self, names):
        """Key prefixes of plugin devices named in names, and of placeholders, anywhere in the set."""
        out = []

        def walk(k, holder):
            for di, d in enumerate(holder.devices):
                dk = '%s.d%d' % (k, di)
                if d.name.endswith(NOT_HERE) or (is_plugin(d) and d.name in names):
                    out.append(dk + '.')
                elif has_chains(d):
                    for ci, ch in enumerate(d.chains):
                        walk('%s.c%d' % (dk, ci), ch)
        s = self.song()
        for k, t in [('t%d' % i, t) for i, t in enumerate(s.tracks)] + \
                [('r%d' % i, t) for i, t in enumerate(s.return_tracks)] + [('m', s.master_track)]:
            walk(k, t)
        return out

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
            self._pos_quiet = time.time() + 1.0  # and doesn't answer with its own position right after
            v = max(0.0, min(v, s.song_length))  # their arrangement can be longer than mine: Live refuses past my end
            if abs(s.current_song_time - v) > 0.05:
                s.current_song_time = v

        def moved():
            t, now = s.current_song_time, time.time()
            last, then = getattr(self, '_pos_last', (t, now))
            self._pos_last = (t, now)
            if now < getattr(self, '_pos_quiet', 0):
                return  # we just took the friend's position
            if s.is_playing:
                expect = last + (now - then) * s.tempo / 60.0
                if abs(t - expect) < 1.0 or (s.loop and abs(t - s.loop_start) < 1.0):
                    return  # just playing along (Live's updates are uneven), or looping
            self._known.pop('s.pos', None)  # a click on the same spot as last time still counts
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
        self._params = {}     # key -> DeviceParameter, to tell automation/modulation apart from edits
        self._ranges = {}
        self._dirty = False
        s = self.song()
        song = lambda: 'Song'
        self._listen(s, 'tracks')
        self._listen(s, 'return_tracks')
        self._prop('s.tempo', s, 'tempo', song, 'Tempo')
        tempo_p = getattr(s.master_track.mixer_device, 'song_tempo', None)
        if tempo_p is not None:
            self._params['s.tempo'] = tempo_p  # tempo automation playing: not an edit
        self._prop('s.play', s, 'is_playing', song, 'Playing')
        self._prop('s.num', s, 'signature_numerator', song, 'Time signature top')
        self._prop('s.den', s, 'signature_denominator', song, 'Time signature bottom')
        self._prop('s.loop', s, 'loop', song, 'Loop')
        self._prop('s.lstart', s, 'loop_start', song, 'Loop start')
        self._prop('s.llen', s, 'loop_length', song, 'Loop length')

        def play(v):
            if v and not s.is_playing:
                s.continue_playing()  # from the position the friend just sent, not from my insert marker
            elif not v and s.is_playing:
                s.stop_playing()
        self._reg['s.play'] = (self._reg['s.play'][0], play, self._reg['s.play'][2])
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
        self._bounce_srcs = set(bare(t.name[:-len(BOUNCE_TAG)]) for t in tracks if t.name.endswith(BOUNCE_TAG))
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
                    ops += [{'op': 'track-', 'i': i, 'name': self._tnames.get(old_t[i])} for i in reversed(gone)]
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
        self._tnames = dict((ptr(t), t.name) for t in tracks)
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
            names = set()
            for t in list(s.tracks) + list(s.return_tracks) + [s.master_track]:
                for d in all_devices(t):
                    if d.name.endswith(NOT_HERE):
                        names.add(d.name[:-len(NOT_HERE)])
                    elif is_plugin(d) and d.name not in have:
                        names.add(d.name)
            self._send({'missing': sorted(names)})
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

    # ---------- bounce: record tracks whose plugins the friend lacks, as audio, in one real-time pass ----------
    def _missing_here(self, t):
        have = self._plugin_items()
        return any(d.name.endswith(NOT_HERE) or (is_plugin(d) and d.name not in have) for d in all_devices(t))

    def _candidates(self, names):
        out = []
        tracks = list(self.song().tracks)
        for i, t in enumerate(tracks):
            if t.name.endswith(BOUNCE_TAG) or t.is_foldable:
                continue
            if i + 1 < len(tracks) and bounce_of(tracks[i + 1], t):
                continue  # already bounced
            used = sorted(set(d.name for d in all_devices(t) if is_plugin(d) and d.name in names))
            if used:
                out.append([i, t.name, used])
        self._send({'candidates': out})

    def _start_bounce(self, req):
        s = self.song()
        if self._bounce:
            raise Exception('a bounce is already running')
        if req.get('range') == 'loop':
            start, end = s.loop_start, s.loop_start + s.loop_length
        else:
            start, end = 0.0, max(getattr(s, 'last_event_time', 0.0), 4.0)
        b = {'loop': s.loop, 'metronome': s.metronome, 'pos': s.current_song_time, 'end': end, 'new': [],
             'armed': [t for t in s.tracks if t.can_be_armed and t.arm], 'steps': [], 'next': 0}
        # One small step per tick with a pause between: setting up a track Live has only just created, in the same
        # moment, crashed Live ("Memory corrupt") on the PC.
        step = b['steps'].append

        def disarm():
            for t in b['armed']:
                t.arm = False  # only the bounce tracks may record
        step(disarm)
        srcs = [s.tracks[i] for i in sorted(req['tracks'], reverse=True)]  # bottom-up: earlier indexes don't shift
        for src in srcs:
            step(lambda src=src: s.create_audio_track(list(s.tracks).index(src) + 1))

        def find():
            tracks = list(s.tracks)
            b['new'] = [tracks[tracks.index(src) + 1] for src in srcs]
            for src, nt in zip(srcs, b['new']):
                nt.name = bare(src.name) + BOUNCE_TAG
        step(find)

        def route(k):
            src, nt = srcs[k], b['new'][k]
            types = list(nt.available_input_routing_types)
            nt.input_routing_type = (next((r for r in types if getattr(r, 'attached_object', None) == src), None) or
                                     next(r for r in types if r.display_name == src.name))  # same name twice: wrong one

        def channel(k):
            src, nt = srcs[k], b['new'][k]
            for want in ('Post Mixer', 'Post FX'):
                ch = next((c for c in nt.available_input_routing_channels if c.display_name == want), None)
                if ch is not None:
                    nt.input_routing_channel = ch
                    break
            for a, b_ in zip(nt.mixer_device.sends, src.mixer_device.sends):  # same reverb/delay feeds
                a.value = b_.value
            nt.current_monitoring_state = 2  # off: record it, don't play it twice

        def arm(k):
            b['new'][k].arm = True
        for k in range(len(srcs)):
            step(lambda k=k: route(k))
            step(lambda k=k: channel(k))
            step(lambda k=k: arm(k))

        def go():
            s.loop, s.metronome = False, False
            s.current_song_time = start
            s.record_mode = True
            s.start_playing()
            b['playing'], b['go_t'] = True, time.time()
            self._send({'bounce': 'recording', 'secs': (end - start) * 60.0 / s.tempo, 'n': len(b['new'])})
        step(go)
        self._bounce = b

    def _bounce_tick(self):
        s, b = self.song(), self._bounce
        if b['steps']:
            if time.time() < b['next']:
                return
            b['next'] = time.time() + 0.3
            try:
                b['steps'].pop(0)()
            except Exception as e:
                b['steps'] = []
                self._bounce = None
                for t in b['armed']:
                    t.arm = True
                self._send({'bounce': 'failed: %s' % e})
            return
        if not b.get('started'):
            if s.is_playing:
                b['started'] = True  # Live starts a beat or so after start_playing(): don't take 'not yet' as 'done'
            elif time.time() - b['go_t'] < 5:
                return
        if s.is_playing and s.current_song_time < b['end']:
            return
        s.stop_playing()
        s.record_mode = False
        s.loop, s.metronome, s.current_song_time = b['loop'], b['metronome'], b['pos']
        for nt in b['new']:
            nt.arm = False
            nt.mute = True  # here the plugin is real; the friend hears the bounce instead
            self._paired.add(ptr(nt))
            try:
                nt.input_routing_type = nt.available_input_routing_types[-1]  # 'No Input' is listed last
            except Exception:
                pass
        for t in b['armed']:
            t.arm = True
        self._bounce = None
        self._flush_at = time.time() + 1.5  # let Live finish writing the recorded files before sending them
        self._send({'bounce': 'done', 'n': len(b['new'])})

    def _pair_mutes(self):
        """Friend's side: once a bounce has audio, play it instead of the source whose plugin is missing here."""
        tracks = list(self.song().tracks)
        for i, t in enumerate(tracks[1:], 1):
            src = tracks[i - 1]
            if ptr(t) in self._paired or not bounce_of(t, src) or not t.arrangement_clips:
                continue
            self._paired.add(ptr(t))
            if self._missing_here(src):
                src.mute, t.mute = True, False

    # ---------- applying the friend's changes ----------
    def _op(self, op):
        s = self.song()
        kind = op['op']
        if kind == 'track+':
            (s.create_midi_track if op['midi'] else s.create_audio_track)(op['i'])
        elif kind == 'track-':
            tracks, i, name = list(s.tracks), op['i'], op.get('name')
            if name is not None and (i >= len(tracks) or tracks[i].name != name):
                same = [j for j, t in enumerate(tracks) if t.name == name]
                if len(same) != 1:
                    return  # not the track they deleted (already gone, or ambiguous): never delete the wrong one
                i = same[0]
            try:
                s.delete_track(i)
            except RuntimeError:
                # Live won't delete the selected track in some states: select a neighbour and try once more
                s.view.selected_track = tracks[i - 1 if i else min(1, len(tracks) - 1)]
                try:
                    s.delete_track(i)
                except RuntimeError:
                    raise Exception("Ableton wouldn't delete '%s' here. Delete it yourself (right-click > Delete)"
                                    % tracks[i].name)
        elif kind == 'dev+':
            holder = self._obj(op['t'])
            dk = op.get('kind') or ('plugin' if op.get('plugin') else 'native')
            if dk == 'native':
                try:
                    holder.insert_device(op['name'], op['i'])
                    return
                except Exception:
                    pass  # older Live or a chain that can't: fall back to the browser
            try:
                self._load_device(holder, op['name'], op['i'], dk)
            except Exception:
                # Not installed here: an empty, renamed rack holds its place so every device after it lines up
                holder.insert_device(PLACEHOLDER.get(op.get('dtype'), 'Audio Effect Rack'), op['i'])
                holder.devices[op['i']].name = op['name'] + NOT_HERE
                self._report_missing()
                raise Exception('%s is not installed here (a placeholder holds its spot)' % op['name'])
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
        if 'candidates' in msg:
            return self._candidates(msg['candidates'])
        if 'bounce' in msg:
            try:
                self._start_bounce(msg['bounce'])
            except Exception as e:
                self._send({'bounce': 'failed: %s' % e})
            return
        if msg.get('full'):
            push = msg['full'] == 'push'
            vals, info = {}, {}
            skip = self._skip_prefixes(set(msg.get('skip', []))) if not push else ()
            for k, (g, _, d) in self._reg.items():
                if any(k.startswith(p) for p in skip) or self._driven(k):
                    continue
                try:
                    vals[k] = g()
                    if push:
                        info[k] = d()
                except Exception:
                    pass
            self._send({'tag': msg['full'], 'ops': [], 'set': vals, 'info': info,
                        'ranges': self._ranges if push else {}})
            return
        here = self._where()  # applying their edits must never move me: plugin loads select tracks, new tracks
        try:                  # and clips select themselves, and a track switch hides my open plugin window
            self._apply_edits(msg)
        finally:
            self._back_to(here)

    def _where(self):
        v = self.song().view
        t = v.selected_track
        return t, getattr(getattr(t, 'view', None), 'selected_device', None), getattr(v, 'detail_clip', None)

    def _back_to(self, here):
        v = self.song().view
        t, dev, clip = here
        for what, now, put in (
                ('track', lambda: v.selected_track, lambda: setattr(v, 'selected_track', t)),
                ('device', lambda: t.view.selected_device, lambda: v.select_device(dev)),
                ('clip', lambda: v.detail_clip, lambda: setattr(v, 'detail_clip', clip))):
            try:
                if now() != (t if what == 'track' else dev if what == 'device' else clip):
                    put()
            except Exception:
                pass  # it was deleted meanwhile (by the friend): nothing to go back to

    def _apply_edits(self, msg):
        for op in msg.get('ops', []):
            try:
                self._op(op)
            except Exception as e:
                self.log_message('AbletonMultiplayer op %r failed: %r' % (op, e))
                self._send({'failed': '%s: %s' % (op.get('name', op['op']), e), 'op': op})
        if msg.get('ops'):
            self._rebuild(False)
        vals = msg.get('set', {})
        first = [k for k in vals if k.endswith('.smp') or k == 's.pos']  # playhead before play
        for batch in (first, [k for k in vals if k not in first]):
            for k in batch:
                r = self._reg.get(k)
                if not r or (k == 's.tempo' and self._driven(k)):  # my tempo automation is playing: leave it
                    continue
                try:
                    r[1](vals[k])
                    # Live starts/stops a moment later: remember what we were told, or that moment comes back
                    # to the friend as 'I pressed play' (with my lagging position, dragging their playhead back)
                    self._known[k] = vals[k] if k == 's.play' else r[0]()
                except Exception as e:
                    self.log_message('AbletonMultiplayer set %s failed: %r' % (k, e))
                    if k not in getattr(self, '_told', set()):
                        self._told = getattr(self, '_told', set()) | {k}
                        self._send({'failed': 'set %s: %s' % (k, e)})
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
        if self._bounce:
            self._bounce_tick()
        self._n += 1
        if self._n % 20 == 0:
            self._pair_mutes()
        if self._bounce or time.time() < self._flush_at:
            self._held |= set(k for k in self._out if k.endswith('.arr'))  # files still being recorded
            self._out -= self._held
        elif self._held:
            self._out |= self._held
            self._held = set()
        vals, info = {}, {}
        for k in self._out:
            r = self._reg.get(k)
            if not r or self._driven(k):  # e.g. tempo automation playing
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
