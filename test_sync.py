# End-to-end check without Ableton: host + joiner apps over the local relay, project transfer with a sample
# that lives outside the project folder, path rewriting in the .als, live change forwarding, sync digest, path guard.
# Run: python test_sync.py   -> prints ok
import gzip
import json
import os
import socket
import tempfile
import time
import tkinter as tk

os.environ['AMP_LOCAL'] = '1'
import app  # noqa: E402
import layout  # noqa: E402

assert app.safe_rel('C:/x') == os.path.join('C_', 'x')  # a drive name becomes a plain folder inside the project
for bad in ('../x', 'a/../../x', '/etc/passwd', '\\\\srv\\x'):
    try:
        app.safe_rel(bad)
        raise SystemExit('safe_rel let %r through' % bad)
    except ValueError:
        pass

tmp = tempfile.mkdtemp()
app.LIBS = []  # don't install into the real Ableton library
app.ableton_window = lambda: (None, None)  # nor look at the real Ableton window
app.PORT = 39299  # the real app may be running and holding the normal ports:
app.RELAY_PORT = 39297  # never talk to its relay
proj = os.path.join(tmp, 'host', 'Song Project')
lib = os.path.join(tmp, 'Samples & Sounds')
os.makedirs(os.path.join(proj, 'Samples'))
os.makedirs(lib)
kick = os.path.join(lib, 'kick.wav')
open(kick, 'wb').write(os.urandom(app.CHUNK * 6 + 5))
snare = os.path.join(tmp, 'snare.wav')
open(snare, 'wb').write(b'snare')
xml_kick = kick.replace('\\', '/').replace('&', '&amp;')
with gzip.open(os.path.join(proj, 'Song.als'), 'wb') as fh:
    fh.write(('<Ableton><FileRef><Path Value="%s" /></FileRef></Ableton>' % xml_kick).encode())

# A real Live project folder: the whole folder goes over (not Backup), not just the files the set uses.
for rel, data in (('Ableton Project Info/Project8_1.cfg', b'cfg'), ('Samples/Processed/Freeze/f.wav', b'frz'),
                  ('Backup/old.als', b'old'), ('.DS_Store', b'x')):
    os.makedirs(os.path.dirname(os.path.join(proj, rel)), exist_ok=True)
    open(os.path.join(proj, rel), 'wb').write(data)
opened = []
app.open_file = opened.append
root = tk.Tk()
app.APPDIR = os.path.join(tmp, 'hostdir')
app.CFG = os.path.join(tmp, 'cfg.json')
os.makedirs(app.APPDIR)
host = app.App(root)
app.APPDIR = os.path.join(tmp, 'joindir')
os.makedirs(app.APPDIR)
joiner = app.App(root)

host.als, host.projdir, host.role, host.ready = os.path.join(proj, 'Song.als'), proj, 'host', True
host.lock_start()
host._bg(host.host_thread)
time.sleep(0.5)
# Drop the joiner's connection once, mid-file: the transfer must resume and still produce identical files.
real_chunk, seen = joiner.receive_chunk, []


def flaky_chunk(m, now):
    real_chunk(m, now)
    seen.append(m['i'])
    if len(seen) == 3:
        joiner.ws.socket.shutdown(socket.SHUT_RDWR)  # abrupt, like wifi dropping


joiner.receive_chunk = flaky_chunk
joiner.code_e.insert(0, 'ws://127.0.0.1:%d/s' % app.RELAY_PORT)
joiner.start_join()


def wait(cond, what):
    for _ in range(150):
        if cond():
            return
        root.update()
        time.sleep(0.1)
    raise SystemExit('timed out: ' + what)


wait(lambda: opened, 'project open')
time.sleep(1)
root.update()
assert len(opened) == 1, opened
got_kick = os.path.join(joiner.projdir, 'Samples', 'Imported', 'kick.wav')
assert open(got_kick, 'rb').read() == open(kick, 'rb').read()
als_text = gzip.open(opened[0]).read().decode()
assert got_kick.replace('\\', '/').replace('&', '&amp;') in als_text, als_text
assert open(os.path.join(joiner.projdir, 'Samples', 'Processed', 'Freeze', 'f.wav'), 'rb').read() == b'frz'
assert os.path.isfile(os.path.join(joiner.projdir, 'Ableton Project Info', 'Project8_1.cfg'))
assert not os.path.exists(os.path.join(joiner.projdir, 'Backup')), os.listdir(joiner.projdir)
assert not os.path.exists(os.path.join(joiner.projdir, '.DS_Store'))

# Mac-only names (a "?" in a sample name) land under a Windows-safe name; a file this computer can't write at
# all is skipped instead of keeping the project from opening.
assert app.safe_rel('Samples/a?b:c.wav') == os.path.join('Samples', 'a_b_c.wav')
joiner.receive_chunk({'rel': 'Samples/what?.wav', 'i': 0, 'n': 1, 'data': b'q'}, time.time())
assert open(os.path.join(joiner.projdir, 'Samples', 'what_.wav'), 'rb').read() == b'q'
joiner.got_project, joiner.pending_proj = False, {'als': 'Song.als', 'map': {}, 'files': ['Song.als', 'f/x']}
open(os.path.join(joiner.projdir, 'f'), 'w').close()  # a file where the folder 'f' should be: can't write f/x
joiner.receive_chunk({'rel': 'f/x', 'i': 0, 'n': 2, 'data': b'x'}, time.time())
assert len(opened) == 2, 'project held back by an unwritable file'
opened.pop()
# Friends: presence keeps the newest post per friend, drops anything that isn't a plain tunnel code.
msgs = [{'event': 'open'}, {'event': 'message', 'topic': 'amp-aaaaaaaaaaaa', 'message': json.dumps({'code': 'a-b-c', 'set': 'Song'})},
        {'event': 'message', 'topic': 'amp-bbbbbbbbbbbb', 'message': json.dumps({'code': 'ws://evil.example/s'})},
        {'event': 'message', 'topic': 'amp-cccccccccccc', 'message': json.dumps({'code': 'x-y'})},
        {'event': 'message', 'topic': 'amp-cccccccccccc', 'message': json.dumps({'code': None})},
        {'event': 'message', 'topic': 'amp-dddddddddddd', 'message': 'not json'}]
pres = app.parse_presence('\n'.join(json.dumps(m) for m in msgs))
assert pres['aaaaaaaaaaaa']['code'] == 'a-b-c' and pres['aaaaaaaaaaaa']['set'] == 'Song', pres
assert pres['bbbbbbbbbbbb']['code'] is None and pres['cccccccccccc']['code'] is None, pres
assert 'dddddddddddd' not in pres
fr = app.App(root)
fr.friend_e.insert(0, 'AAAA-aaaa-AAAA')
fr.add_friend()
assert 'aaaaaaaaaaaa' in fr.cfg['friends'] and 'aaaaaaaaaaaa' in fr.friend_w
fr.presence = pres
fr.show_friends()
assert fr.friend_w['aaaaaaaaaaaa']['live'] and fr.friend_w['aaaaaaaaaaaa']['join'].winfo_manager()
fr.presence = {}
fr.show_friends()
assert not fr.friend_w['aaaaaaaaaaaa']['live'] and not fr.friend_w['aaaaaaaaaaaa']['join'].winfo_manager()
fr.remove_friend('aaaaaaaaaaaa')
assert 'aaaaaaaaaaaa' not in fr.cfg['friends']

# The Ableton script that ships with the app is the version the app waits for.
assert 'VERSION = %d ' % app.SCRIPT_VERSION in open(os.path.join(
    app.HERE, 'remote_script', 'AbletonMultiplayer', '__init__.py'), encoding='utf-8').read()

# Joiner's Ableton "reloads" (we fake it with a socket pair); host's Ableton sends a clip using an outside sample.
a, b = socket.socketpair()
joiner.local, joiner.ready, joiner.wait_reload = a, True, None
fake_host_ableton = socket.create_connection(('127.0.0.1', app.PORT))
fake_host_ableton.sendall((json.dumps({'ops': [], 'set': {'t0.c0': [4.0, snare, None], 's.tempo': 128.0},
                                       'info': {'s.tempo': 'Song › Tempo: 128'}}) + '\n').encode())
b.settimeout(10)
msg = json.loads(b.makefile('rb').readline())
path = msg['set']['t0.c0'][1]
assert msg['set']['s.tempo'] == 128.0
assert path == os.path.join(joiner.projdir, 'Samples', 'Imported', 'snare.wav'), path
assert open(path, 'rb').read() == b'snare'

# Reverse: the joiner (Mac) drops a sample from its own library onto a track; the host must get file + valid path.
c, d = socket.socketpair()
host.local = c
d.settimeout(10)
clap = os.path.join(tmp, 'mac lib', 'clap.wav')
os.makedirs(os.path.dirname(clap))
open(clap, 'wb').write(os.urandom(app.CHUNK + 7))
joiner.from_ableton({'ops': [], 'set': {'t1.arr': [[8.0, 4.0, clap, None]]}, 'info': {}})
msg = json.loads(d.makefile('rb').readline())
hpath = msg['set']['t1.arr'][0][2]
assert os.path.isfile(hpath) and open(hpath, 'rb').read() == open(clap, 'rb').read(), hpath
# ...and when that comes back (host echo / FIX), the joiner maps it to its own original file.
assert joiner.path_in(host.path_out(hpath)) == os.path.normpath(clap), joiner.path_in(host.path_out(hpath))

# Sync on save: the joiner saves (automation etc. live in the file); the host loads it with ITS sample paths.
saves = []
host.show_save = saves.append
joiner.als_mtime = os.path.getmtime(joiner.als)
os.utime(joiner.als, (time.time() + 5, time.time() + 5))  # "Ctrl+S" on the joiner
joiner.watch_save()
wait(lambda: saves, 'save arrives at host')
host.pending_save = saves[0]
opened.clear()
host.load_save()
assert opened == [host.als], opened
loaded = gzip.open(host.als).read().decode()
assert xml_kick in loaded, loaded  # host's own original kick path, not the joiner's copy
assert any('before' in f for f in os.listdir(os.path.join(proj, 'Backup'))), os.listdir(os.path.join(proj, 'Backup'))
host.ready = True

# Same set on both sides (different local sample paths) must hash the same.
host.make_digest({'t0.c0': [4.0, snare, None], 't0.name': 'Bass', 's.tempo': 128.0})
joiner.make_digest({'t0.c0': [4.0, path, None], 't0.name': 'Bass', 's.tempo': 128.0})
assert host.mine[0] == joiner.mine[0], (host.mine, joiner.mine)
# Knobs in a different order (other Live version) hash the same; knobs only one side has are marked benign.
host.make_digest({'t1.d0.p0': ['Gain', 0.5], 't1.d0.p1': ['L On', 1.0], 't1.d0.p2': ['Fe Loop', 0.3]})
joiner.make_digest({'t1.d0.p0': ['L On', 1.0], 't1.d0.p1': ['Gain', 0.5]})
wait(lambda: host.theirs and host.theirs[0].get('t1') == joiner.mine[0]['t1'], 'digest reaches host')
host.explain({'t1': joiner.mine_vals['t1']})
assert (host.mine[0]['t1'], joiner.mine[0]['t1']) in host.benign, host.benign
assert host.mine[0]['t1'] != joiner.mine[0]['t1']  # hashes do differ: the benign list is what keeps it quiet
host.mine = host.theirs = None
# Cursor mapping: same track, different screens, zoom and scroll -> lands on the same track on the other side.
def fake_layout(scroll, sc, x0):
    lanes, top = [], 150 - scroll
    for p in [('Drums',), ('Drums', 'Kick'), ('Drums', 'Snare'), ('Bass',), ('Lead',)]:
        h = 40 * sc if len(p) == 2 or p == ('Bass',) or p == ('Lead',) else 120 * sc
        lanes.append({'p': p, 'o': 0, 'lo': 0, 'top': top, 'h': h, 'pinned': False})
        top += 20 * sc if len(p) == 1 and p == ('Drums',) else h
    lanes.append({'p': ('Main',), 'o': 0, 'lo': 0, 'top': 700, 'h': 60 * sc, 'pinned': True})
    return {'scale': sc, 'tl': (x0, 150, x0 + 900 * sc, 760), 'arr': (x0, 110, x0 + 1100 * sc, 760),
            'lanes': lanes, 'pinned_top': 700, 'panes': {'Browser': (0, 80, x0 - 10, 760)}}


a, b = app.App.__new__(app.App), app.App.__new__(app.App)
a.lay, b.lay = fake_layout(0, 1.0, 400), fake_layout(300, 1.5, 300)
a.lay['t'] = b.lay['t'] = time.time()
snare_a = a.lay['lanes'][2]
m = a.to_space(400 + 450, snare_a['top'] + 10, (0, 0, 1920, 1080))
assert m['lane'][0] == ('Drums', 'Snare') and abs(m['xf'] - 0.5) < 1e-9, m
x, y, edge = b.from_space(json.loads(json.dumps(m)), (0, 0, 2560, 1440))  # through JSON like the real thing
snare_b = b.lay['lanes'][2]
assert edge == 'up' and abs(x - (300 + 450 * 1.5)) < 1e-6, (x, y, edge)  # B scrolled past it -> arrow at the top
b.lay = fake_layout(0, 1.5, 300)
x, y, edge = b.from_space(json.loads(json.dumps(m)), (0, 0, 2560, 1440))
assert edge is None and abs(y - (b.lay['lanes'][2]['top'] + 10 * 1.5)) < 1e-6, (x, y)
folded = fake_layout(0, 1.5, 300)
folded['lanes'] = [ln for ln in folded['lanes'] if ln['p'][-1] != 'Snare']  # B folded the Drums group
x, y, edge = b.from_space.__func__(type('B', (), {'lay': folded})(), json.loads(json.dumps(m)), (0, 0, 2560, 1440))
assert edge is None and y == folded['lanes'][0]['top'] + 15, (y, folded['lanes'][0])
# Zoom/scroll left-right: A at 10 px/beat from bar 1; B zoomed in 4x, scrolled to beat 40. Beat 45 lands on beat 45.
a.lay['beat'], b.lay['beat'] = (400, 0.0, 10.0), (300, 40.0, 40.0)
m = a.to_space(400 + 450, snare_a['top'] + 10, (0, 0, 1920, 1080))
assert abs(m['xb'] - 45) < 1e-9, m
x, y, edge = b.from_space(json.loads(json.dumps(m)), (0, 0, 2560, 1440))
assert edge is None and abs(x - (300 + 5 * 40)) < 1e-6, (x, edge)
b.lay['beat'] = (300, 100.0, 40.0)  # B looks at beat 100 onward: A is earlier
assert b.from_space(json.loads(json.dumps(m)), (0, 0, 2560, 1440))[2] == 'left'
a.lay.pop('beat'), b.lay.pop('beat')
a.lay['t'] = time.time() - 5
assert 'lane' not in a.to_space(400 + 450, snare_a['top'] + 10, (0, 0, 1920, 1080))  # stale: no lane claims
# The Mac's own quirks: lanes as separate rows, ', Armed' in names, other auto numbers; group header rows.
mac = layout._finish((0, 0, 1500, 900), {}, (400, 100, 1400, 800), (400, 150, 1200, 800),
                     [(('tonal',), 150, 34, 0), (('Automation Lane Header',), 185, 51, 0),
                      (('5-Keys, Armed',), 238, 17, 0), (('Automation Lane Header',), 256, 68, 0),
                      (('Main',), 760, 17, 0)])
assert [(l['p'][-1], l['top'], l['h']) for l in mac['lanes']] == [('tonal', 150, 86), ('5-Keys, Armed', 238, 86),
                                                                   ('Main', 760, 17)], mac['lanes']
pc = layout._finish((0, 0, 1920, 1080), {}, (400, 100, 1600, 900), (400, 150, 1300, 900),
                    [(('tonal',), 150, 400, 0), (('tonal', '6 Keys'), 238, 88, 1), (('Main',), 860, 19, 0)])
saved_lay = a.lay, b.lay
a.lay, b.lay = dict(mac, t=time.time()), dict(pc, t=time.time())
m = a.to_space(600, 238 + 43, (0, 0, 1500, 900))  # middle of the Mac's Keys track
x, y, edge = b.from_space(json.loads(json.dumps(m)), (0, 0, 1920, 1080))
assert edge is None and abs(y - (238 + 44)) < 1e-6, (m, y)
m = a.to_space(600, 150 + 43, (0, 0, 1500, 900))  # middle of the Mac's group header row
y = b.from_space(json.loads(json.dumps(m)), (0, 0, 1920, 1080))[1]
assert abs(y - (150 + 44)) < 1e-6, (m, y)  # middle of the PC's header (88 tall), not of the whole group (400)
# Over the bar ruler (above the lanes): left/right still by beat
a.lay['beat'], b.lay['beat'] = (400, 0.0, 10.0), (400, 0.0, 20.0)
a.lay['panes'], b.lay['panes'] = {'Arrangement': (400, 100, 1400, 800)}, {'Arrangement': (400, 100, 1600, 900)}
m = a.to_space(500, 120, (0, 0, 1500, 900))
x, y, edge = b.from_space(json.loads(json.dumps(m)), (0, 0, 1920, 1080))
assert abs(x - 600) < 1e-6 and edge is None, (m, x)
a.lay, b.lay = saved_lay
# A friend's cursor actually draws (it crashed when measuring hidden labels).
host.ableton_rect = lambda: (0, 0, 1920, 1080)
host.lay = dict(fake_layout(0, 1.0, 400), t=time.time())
host.on_remote({'t': 'cur', 'name': 'Pal', 'down': True, 'rdown': False, 'x': .5, 'y': .5,
                'lane': [['Drums', 'Kick'], 0, 0], 'fy': .5, 'xf': .2})
host.root.after = lambda *x: None
host.frame()
assert host.cursors['Pal']['shown'] and host.cursors['Pal']['canvas'].bbox('tag'), 'cursor not drawn'

# Sync check ignores audio clip lengths (can't be set) and float noise, but not real differences.
assert host.comparable('t1.arr', [[0.0, 7.9, 'x.wav', None]]) == host.comparable('t1.arr', [[0.0, 16.0, 'x.wav', None]])
assert host.comparable('t1.arr', [[0.0, 4.0, None, []]]) != host.comparable('t1.arr', [[0.0, 8.0, None, []]])
assert host.comparable('t1.d0.p1', 0.30000001) == host.comparable('t1.d0.p1', 0.3)

m = a.to_space(100, 300, (0, 0, 1920, 1080))  # in the browser: offset in UI units
assert m['pane'] == 'Browser' and b.from_space(m, (0, 0, 2560, 1440))[:2] == (150, 80 + 220 * 1.5)
# Rejoin after an app restart: files already on disk are not downloaded again; only the set itself is.
del root.after  # the cursor test above switched timers off: back on
root.after(16, host.tick)
host.mark_dirty()  # host edited the set since its last save
app.APPDIR = os.path.join(tmp, 'joindir')
j2 = app.App(root)
got, real2 = [], j2.receive_chunk
j2.receive_chunk = lambda m, now: (got.append(m['rel']), real2(m, now))
opened.clear()
j2.code_e.insert(0, 'ws://127.0.0.1:%d/s' % app.RELAY_PORT)
j2.start_join()
# The host's set changed since its last save (live edits): it asks to save first, so the friend gets those edits.
wait(lambda: 'SAVE YOUR SET' in host.say_lbl.cget('text'), 'host asked to save')
assert not opened
os.utime(host.als, (time.time() + 9, time.time() + 9))  # Ctrl+S
wait(lambda: opened, 'rejoin opens the project')
assert got and not any('kick' in r for r in got), got
assert open(got_kick, 'rb').read() == open(kick, 'rb').read()
host.on_remote({'t': 'have', 'files': ['Samples/old.wav']})  # ...and live sync doesn't resend what they have
assert 'Samples/old.wav' in host.shared
# A file Ableton holds open can't be overwritten: the new one lands next to it, and the set points there.
j2.projdir = os.path.join(tmp, 'locked')
os.makedirs(os.path.join(j2.projdir, 'Samples', 'x.wav'))  # a folder: opening it to write fails like a locked file
j2.receive_chunk({'rel': 'Samples/x.wav', 'i': 0, 'n': 1, 'data': b'abc'}, time.time())
assert 'Samples/x.wav' in j2.done_files and open(j2.alias['Samples/x.wav'], 'rb').read() == b'abc', j2.alias
# A sample that arrives before we know the project folder is dropped (the project download brings it), not a crash.
j2.projdir = None
j2.receive_chunk({'rel': 'Samples/y.wav', 'i': 0, 'n': 1, 'data': b'abc'}, time.time())
# Own undo: Ctrl+Z only ever undoes MY edits. Friend's edit on top -> we undo mine ourselves (and Ableton never sees
# the key); my edit on top -> Ableton's own undo runs (it can undo anything), and isn't recorded as a new edit.
out, local = [], []
host.send, host.to_local = (lambda m, **kw: out.append(m)), local.append
host.peer, host.peer_t, host.my_undo, host.last_author = 'Pal', time.time(), [], None
host.vals.update({'t0.vol': ['Volume', 0.5], 't2.vol': ['Volume', 0.5]})
host.from_ableton({'ops': [], 'set': {'t0.vol': ['Volume', 0.6]}, 'info': {'t0.vol': 'Drums › Volume: -3 dB'}})
host.from_ableton({'ops': [], 'set': {'t0.vol': ['Volume', 0.7], 't2.vol': ['Volume', 0.9]}, 'info': {}})  # same drag
host.on_remote({'t': 'live', 'name': 'Pal', 'ops': [], 'set': {'t2.vol': ['Volume', 0.1]}, 'info': {}})
assert host.last_author == 'friend' and len(host.my_undo) == 1, host.my_undo
assert host.on_undo_key() is True
wait(lambda: 'Undid' in host.say_lbl.cget('text'), 'own undo')
assert local[-1]['set'] == {'t0.vol': ['Volume', 0.5]}, local[-1]  # mine back; t2 (friend changed it since) left alone
assert out[-1]['t'] == 'live' and out[-1]['set'] == {'t0.vol': ['Volume', 0.5]}, out[-1]
assert 'left alone' in host.say_lbl.cget('text')
assert host.on_undo_key() is True  # still the friend's edit on top: never let Ableton undo it
wait(lambda: 'Nothing of yours' in host.say_lbl.cget('text'), 'nothing to undo')
host.from_ableton({'ops': [], 'set': {'t0.vol': ['Volume', 0.8]}, 'info': {}})
assert host.on_undo_key() is False and host.my_undo == []  # mine on top: Ableton undoes it
host.from_ableton({'ops': [], 'set': {'t0.vol': ['Volume', 0.5]}, 'info': {}})  # ...which Live reports back
assert host.my_undo == [] and host.vals['t0.vol'] == ['Volume', 0.5]
print('ok')
