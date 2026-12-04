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

for bad in ('../x', 'a/../../x', 'C:/x', '/etc/passwd', '\\\\srv\\x'):
    try:
        app.safe_rel(bad)
        raise SystemExit('safe_rel let %r through' % bad)
    except ValueError:
        pass

tmp = tempfile.mkdtemp()
app.LIBS = []  # don't install into the real Ableton library
app.PORT = 39299  # the real app may be running and holding the normal port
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

# Same set on both sides (different local sample paths) must hash the same.
host.make_digest({'t0.c0': [4.0, snare, None], 't0.name': 'Bass', 's.tempo': 128.0})
joiner.make_digest({'t0.c0': [4.0, path, None], 't0.name': 'Bass', 's.tempo': 128.0})
assert host.mine[0] == joiner.mine[0], (host.mine, joiner.mine)
print('ok')
