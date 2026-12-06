# Offline check of the Remote Script's rack sync: a fake Live API, two script instances, and the rule that
# whatever structure edit A makes (devices, racks, chains, nested devices) B ends up with after applying A's ops.
# Run: python test_script.py   -> prints ok
import itertools
import sys
import types

ids = itertools.count(1)


class Obj:
    """Any Live object: unique _live_ptr, and add_/remove_*_listener for every property."""
    def __init__(self, **kw):
        self._live_ptr = next(ids)
        self.__dict__.update(kw)

    def __getattr__(self, name):
        if name.startswith(('add_', 'remove_')) and name.endswith('_listener'):
            return lambda fn: None
        raise AttributeError(name)


def param(name, v=0.0):
    p = Obj(name=name, value=v, min=0.0, max=1.0)
    p.str_for_value = lambda x: '%.2f' % x
    p.listeners = []
    p.add_value_listener = p.listeners.append
    p.remove_value_listener = lambda fn: fn in p.listeners and p.listeners.remove(fn)
    return p


def mixer():
    return Obj(volume=param('Volume', .85), panning=param('Pan', .5), sends=[])


class Chain(Obj):
    def __init__(self, parent, name='Chain'):
        super().__init__(devices=[], name=name, mute=False, solo=False, mixer_device=mixer(), in_note=36,
                         canonical_parent=parent)

    def insert_device(self, name, i):
        self.devices.insert(i, make(name, self))

    def delete_device(self, i):
        del self.devices[i]


class Device(Obj):
    def __init__(self, cls, display, parent, rack=False):
        super().__init__(class_name=cls, class_display_name=display, name=display, canonical_parent=parent,
                         parameters=[param('Device On', 1.0), param('A'), param('B')], can_have_chains=rack,
                         chains=[], sample=None, type=1 if rack or 'Simpler' in cls else 2)

    def insert_chain(self, i):
        self.chains.insert(i, Chain(self))

    def delete_chain(self, i):
        del self.chains[i]


def make(name, parent):
    return Device({'Drum Rack': 'DrumGroupDevice', 'Instrument Rack': 'InstrumentGroupDevice',
                   'Simpler': 'OriginalSimpler'}.get(name, name.replace(' ', '')), name, parent,
                  rack=name.endswith('Rack'))


class Track(Obj):
    def __init__(self, name):
        super().__init__(devices=[], name=name, mute=False, solo=False, mixer_device=mixer(), is_foldable=False,
                         clip_slots=[], arrangement_clips=[], has_midi_input=True)

    insert_device = Chain.insert_device
    delete_device = Chain.delete_device


class Song(Obj):
    def __init__(self):
        super().__init__(tracks=[Track('Drums'), Track('Bass')], return_tracks=[], master_track=Track('Main'),
                         tempo=120.0, is_playing=False, current_song_time=0.0, song_length=1000.0, loop=False, loop_start=0.0,
                         loop_length=8.0, last_event_time=32.0, metronome=True, record_mode=False,
                         signature_numerator=4, signature_denominator=4)
        self.view = Obj(selected_track=self.tracks[0], selected_parameter=None)
        self.view.select_device = lambda d: None

    def start_playing(self):
        self.is_playing = True

    def stop_playing(self):
        self.is_playing = False

    def continue_playing(self):
        self.is_playing = True

    def create_midi_track(self, i):
        t = Track('MIDI')
        t.available_input_routing_types = [Obj(display_name=x.name) for x in self.tracks] + [Obj(display_name='No Input')]
        t.available_input_routing_channels = [Obj(display_name='Post FX'), Obj(display_name='Post Mixer')]
        t.arm, t.can_be_armed, t.current_monitoring_state = False, True, 1
        self.tracks.insert(i, t)

    create_audio_track = create_midi_track

    def delete_track(self, i):
        del self.tracks[i]


# fake Live + _Framework so the real script imports
live = types.ModuleType('Live')
for mod, cls in (('Track', Track), ('Chain', Chain), ('RackDevice', Device), ('Song', Song),
                 ('SimplerDevice', Device), ('DrumChain', Chain), ('Clip', Obj), ('Application', Obj)):
    setattr(live, mod, types.SimpleNamespace(**{mod: cls}))
sys.modules['Live'] = live
fw = types.ModuleType('_Framework')
cs = types.ModuleType('_Framework.ControlSurface')


class ControlSurface:
    def __init__(self, c):
        self._song = c

    def song(self):
        return self._song

    def log_message(self, *a):
        print('  live log:', *a)


cs.ControlSurface = ControlSurface
sys.modules['_Framework'], sys.modules['_Framework.ControlSurface'] = fw, cs
sys.path.insert(0, 'remote_script')
from AbletonMultiplayer import Multiplayer  # noqa: E402
import AbletonMultiplayer  # noqa: E402
AbletonMultiplayer.PORT = 9  # nothing listens there: never reach a real running app


def shape(holder):
    out = []
    for d in holder.devices:
        out.append([d.class_display_name] + ([[c.in_note, shape(c)] for c in d.chains] if d.can_have_chains else []))
    return out


def song_shape(s):
    return [[t.name, shape(t)] for t in s.tracks]


A, B = Multiplayer(Song()), Multiplayer(Song())
for x in (A, B):
    x._rebuild(push=True)


def sync(edit):
    edit(A.song())
    A._rebuild(push=True)
    ops, A._ops = A._ops, []
    vals = {k: r[0]() for k, r in A._reg.items() if not k.startswith('v.')}
    B._apply({'ops': ops, 'set': vals})
    assert song_shape(A.song()) == song_shape(B.song()), (ops, song_shape(A.song()), song_shape(B.song()))
    return ops


# 1. drop a Drum Rack on Drums, then give it two pads with a Simpler each (one edit = one tick)
def kit(s):
    t = s.tracks[0]
    t.insert_device('Drum Rack', 0)
    rack = t.devices[0]
    for note in (36, 38):
        rack.insert_chain(len(rack.chains))
        rack.chains[-1].in_note = note
        rack.chains[-1].insert_device('Simpler', 0)


sync(kit)
# 2. add an effect inside the second pad, after its Simpler (a nested edit, not a top-level one)
ops = sync(lambda s: s.tracks[0].devices[0].chains[1].insert_device('Saturator', 1))
assert [o['op'] for o in ops] == ['dev+'] and ops[0]['t'] == 't0.d0.c1', ops
# 3. a device before the rack shifts every index: must not look like the rack was replaced
ops = sync(lambda s: s.tracks[0].insert_device('EQ Eight', 0))
assert [o['op'] for o in ops] == ['dev+'] and ops[0]['t'] == 't0', ops
# 4. remove a pad
sync(lambda s: s.tracks[0].devices[1].delete_chain(0))
# 5. a knob deep inside a rack, and a rack chain's volume, reach the other side
a_rack = A.song().tracks[0].devices[1]
a_rack.chains[0].devices[1].parameters[1].value = 0.7
a_rack.chains[0].mixer_device.volume.value = 0.3
key, ckey = 't0.d1.c0.d1.p1', 't0.d1.c0.vol'
B._apply({'set': {key: A._reg[key][0](), ckey: A._reg[ckey][0]()}})
b_rack = B.song().tracks[0].devices[1]
assert b_rack.chains[0].devices[1].parameters[1].value == 0.7 and b_rack.chains[0].mixer_device.volume.value == 0.3
# 6. a new track that arrives with an instrument rack already on it
sync(lambda s: (s.create_midi_track(2), s.tracks[2].insert_device('Instrument Rack', 0),
                s.tracks[2].devices[0].insert_chain(0), s.tracks[2].devices[0].chains[0].insert_device('Operator', 0)))
# 7. Simpler mode change swaps its knob list: B gets the mode first, then the right knobs
class Enum(int):
    values = None


Enum.values = {i: Enum(i) for i in range(3)}
for side in (A, B):
    smp = side.song().tracks[0].devices[1].chains[0].devices[0]
    smp.playback_mode = Enum(0)
    smp.sample = Obj(file_path='/s/kick.wav', gain=1.0, slicing_style=Enum(0))
    side._rebuild(push=False)
a_smp = A.song().tracks[0].devices[1].chains[0].devices[0]
a_smp.playback_mode = Enum(2)
a_smp.sample.gain = 0.5
a_smp.parameters = [param('Device On', 1.0), param('Slice Sens', 0.9)]  # Live swaps knobs on mode change
A._out.add('t0.d1.c0.d0.smp')
A._rebuild(push=True)
vals = {k: A._reg[k][0]() for k in A._out if k in A._reg}
assert 't0.d1.c0.d0.p1' in vals, sorted(vals)  # all knobs of the swapped device get re-sent
b_smp = B.song().tracks[0].devices[1].chains[0].devices[0]
real_put = None


def swap_on_mode(k, put):
    def wrapped(v):
        put(v)
        if b_smp.playback_mode == 2:
            b_smp.parameters = [param('Device On', 1.0), param('Slice Sens', 0.0)]
    return wrapped


B._reg['t0.d1.c0.d0.smp'] = (B._reg['t0.d1.c0.d0.smp'][0], swap_on_mode('', B._reg['t0.d1.c0.d0.smp'][1]),
                             B._reg['t0.d1.c0.d0.smp'][2])
B._apply({'set': vals})
assert b_smp.playback_mode == 2 and b_smp.sample.gain == 0.5, (b_smp.playback_mode, b_smp.sample.gain)
assert b_smp.parameters[1].value == 0.9, b_smp.parameters[1].value
# 8. playhead: a click while stopped is sent; B starts playing from there
sa, sb = A.song(), B.song()
moved = [fn for _, fn in A._listeners if getattr(fn, '__name__', '') == 'moved'][0]
A._out.clear()
sa.current_song_time = 16.0
moved()
assert 's.pos' in A._out
moved()  # playing along / no change while stopped would still count; that's fine, value-equal sends are dropped
sb.is_playing = False
B._apply({'set': {'s.play': True, 's.pos': 16.0}})
assert sb.current_song_time == 16.0 and sb.is_playing
B._out.add('s.play')  # Live then reports 'playing' on B: that must not go back to A as a press of play
sent_b = []
B._send = sent_b.append
B._tick()
assert not any('s.play' in m.get('set', {}) for m in sent_b), sent_b
B._apply({'set': {'s.play': False, 's.pos': 20.0}})
assert not sb.is_playing
# clicking the same spot again is sent again
A._known['s.pos'] = 16.0
A._out.clear()
sa.current_song_time = 16.0
moved()
assert 's.pos' in A._out and 's.pos' not in A._known
# 9. bounce: Bass uses a plugin the friend lacks -> a muted-here audio track records under it, then all restored
sa = A.song()
bass = sa.tracks[1]
bass.devices.append(Device('PluginDevice', 'Serum', bass))
bass.devices[-1].name = 'Serum'
for t in sa.tracks:
    t.arm, t.can_be_armed = getattr(t, 'arm', False), True
sa.tracks[0].arm = True  # the user had Drums armed
A._rebuild(push=True)
sent = []
A._send = sent.append
A._apply({'candidates': ['Serum']})
assert sent[-1] == {'candidates': [[1, 'Bass', ['Serum']]]}, sent
A._apply({'bounce': {'tracks': [1], 'range': 'song'}})
import AbletonMultiplayer as _am
_t = [1000.0]
_am.time.time = lambda: _t[0]
for _ in range(20):  # staged: one step per tick, 0.3 s apart
    _t[0] += 0.5
    A._tick()
    if A._bounce.get('playing'):
        break
assert sent[-1]['bounce'] == 'recording', sent[-1]
nt = sa.tracks[2]
assert nt.name == 'Bass [bounce]' and nt.arm and nt.input_routing_type.display_name == 'Bass', nt.__dict__
assert nt.input_routing_channel.display_name == 'Post Mixer' and nt.current_monitoring_state == 2
assert sa.is_playing and sa.record_mode and not sa.tracks[0].arm and not sa.metronome
_t[0] += 1
A._tick()
assert A._bounce  # still recording
sa.current_song_time = 40.0  # past the song end
_t[0] += 1
A._tick()
assert not A._bounce and not sa.is_playing and not sa.record_mode and sa.metronome and sa.tracks[0].arm
assert nt.mute and not nt.arm and sent[-1]['bounce'] == 'done', sent[-1]
A._rebuild(push=True)
assert 't2.mute' not in A._reg and 't1.mute' not in A._reg and 't0.mute' in A._reg  # pair mutes stay local
# 10. a plugin B doesn't have: a renamed placeholder rack takes its slot, so later devices still line up
told = []
B._send = told.append
B._plugins = {}
B._report_missing = lambda: told.append({'missing': 'rescan'})
b_bass = B.song().tracks[1]
B._apply({'ops': [{'op': 'dev+', 't': 't1', 'i': 0, 'kind': 'plugin', 'plugin': True, 'name': 'Serum', 'dtype': 1,
                   'track': 'Bass'}]})
assert b_bass.devices[0].class_display_name == 'Instrument Rack' and b_bass.devices[0].name == 'Serum (not installed)'
assert any('not installed here' in str(m.get('failed', '')) for m in told), told
assert B._skip_prefixes(set()) == ['t1.d0.'], B._skip_prefixes(set())
# 12. automation playing / macro-driven knobs: not sent, not overwritten, not in the sync check
A._rebuild(push=True)
key = 't0.d1.c0.d1.p1'
kp = A._params[key]
kp.automation_state, kp.is_enabled = 1, True
A._out.clear()
kp.value = 0.2
assert kp.listeners
for fn in kp.listeners:
    fn()
assert key not in A._out, 'automation playback was sent as an edit'
kp.automation_state = 0
for fn in kp.listeners:
    fn()
assert key in A._out, 'a real edit was not sent'
kp.automation_state = 1
A._reg[key][1]([kp.name, 0.9])
assert kp.value == 0.2, 'friend overwrote my playing automation'
kp.automation_state, kp.is_enabled = 0, False  # a macro drives it
assert A._driven(key)
kp.is_enabled = True
assert not A._driven(key)
# ...and both sides hear when someone makes a mapping (it only travels with a save), once
notes = []
A._send = notes.append
kp.is_enabled = False
for _ in range(3):
    for fn in kp.listeners:
        fn()
kp.is_enabled = True
for fn in kp.listeners:
    fn()
said = [m['mapped'] for m in notes if 'mapped' in m]
assert len(said) == 2 and 'mapped to a macro or LFO' in said[0] and 'unmapped' in said[1], notes
A._send = sent.append
# 13. Live's automatic track numbers are not renames; real renames still apply
t0 = B.song().tracks[0]
t0.name = '1-Drums'
B._rebuild(push=False)
B._apply({'set': {'t0.name': '2-Drums'}})
assert t0.name == '1-Drums', t0.name
B._apply({'set': {'t0.name': 'Kicks'}})
assert t0.name == 'Kicks', t0.name
B._apply({'set': {'s.num': 3, 's.lstart': 8.0}})
assert B.song().signature_numerator == 3 and B.song().loop_start == 8.0
# 14. arrangement MIDI clip: Live re-creates it with a length off in the last digit; notes must still land
class Clip(Obj):
    def __init__(self, start, length):
        super().__init__(start_time=start, length=length + 1e-9, is_midi_clip=True, notes=[], loop_start=0.0)

    def get_notes_extended(self, *a):
        return [Obj(pitch=p, start_time=st, duration=d, velocity=v, mute=m) for p, st, d, v, m in self.notes]

    def remove_notes_extended(self, *a):
        self.notes = []

    def add_new_notes(self, specs):
        self.notes += [[n.pitch, n.start_time + 1e-9, n.duration, n.velocity, n.mute] for n in specs]


AbletonMultiplayer.Live.Clip.MidiNoteSpecification = lambda **kw: Obj(**kw)
tb = B.song().tracks[0]
tb.create_midi_clip = lambda start, length: tb.arrangement_clips.append(Clip(start, length))
tb.delete_clip = tb.arrangement_clips.remove
B._rebuild(push=False)
want = [[96.0, 7.2787, None, [[60, 0.3485, 0.3405, 100.0, False]]]]
B._reg['t0.arr'][1](want)
first = tb.arrangement_clips[0]
B._reg['t0.arr'][1](want)  # again: same clip kept, notes there
assert tb.arrangement_clips == [first] and len(first.notes) == 1, (tb.arrangement_clips, first.notes)
# 15. an audio clip the friend's side re-creates gets their warp mode, warping, gain and pitch, not Live's defaults
def audio_clip(f, start):
    c = Obj(start_time=start, length=32.0, is_midi_clip=False, file_path=f,
            warping=True, warp_mode=0, gain=0.4, pitch_coarse=0, pitch_fine=0.0)
    tb.arrangement_clips.append(c)


tb.create_audio_clip = audio_clip
B._reg['t0.arr'][1]([[0.0, 8.0, 'a.wav', None, [False, 4, 0.7, -12, 0.0]]])
c = [c for c in tb.arrangement_clips if not c.is_midi_clip][0]
assert (c.warping, c.warp_mode, c.gain, c.pitch_coarse) == (False, 4, 0.7, -12), vars(c)
assert B._reg['t0.arr'][0]() == [[0.0, 32.0, 'a.wav', None, [False, 4, 0.7, -12, 0.0]]], B._reg['t0.arr'][0]()
# 11. track- only deletes the track the friend deleted (by name), wherever it sits now
sb = B.song()
n0 = [t.name for t in sb.tracks]
B._apply({'ops': [{'op': 'track-', 'i': 0, 'name': 'Nope'}]})
assert [t.name for t in sb.tracks] == n0  # not there: nothing deleted
B._apply({'ops': [{'op': 'track-', 'i': 0, 'name': n0[1]}]})
assert [t.name for t in sb.tracks] == [n0[0]] + n0[2:], [t.name for t in sb.tracks]
# 16. the friend's edits never move my selection (Live selects new tracks; plugin loads select their track)
sb = B.song()
mine = sb.tracks[0]
sb.view.selected_track = mine
real_create = sb.create_midi_track
sb.create_midi_track = lambda i: (real_create(i), setattr(sb.view, 'selected_track', sb.tracks[i]))
B._apply({'ops': [{'op': 'track+', 'i': 1, 'midi': True}]})
assert sb.view.selected_track is mine, sb.view.selected_track
# 17. a playhead click past the end of my arrangement lands at my end (Live refuses past it)
B._reg['s.pos'][1](5000.0)
assert B.song().current_song_time == 1000.0, B.song().current_song_time
print(song_shape(B.song()))
print('ok')
