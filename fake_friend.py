# Pretends to be a friend so you can test with one Ableton.
#   python fake_friend.py               (joins your own session on this computer)
#   python fake_friend.py some-code-words   (joins through the internet, like a real friend)
# Its cursor glides to a spot, clicks, and drags a real knob in your set; then picks another.
import json
import random
import sys
import threading
import time

from app import open_ws  # same connect logic as the real app (DNS fallback)

sys.stdout.reconfigure(line_buffering=True)
arg = sys.argv[1] if len(sys.argv) > 1 else ''
url = 'wss://%s.trycloudflare.com/s' % arg if arg else 'ws://127.0.0.1:39218/s'
me = 'Fake Friend'
state, info, ranges = {}, {}, {}
lock = threading.Lock()


def ease(p):  # ease-in-out cubic
    return 4 * p ** 3 if p < .5 else 1 - (-2 * p + 2) ** 3 / 2


with open_ws(url, max_size=None, ping_timeout=None) as ws:
    def send(**m):
        with lock:
            ws.send(json.dumps(m))

    def listen():
        for raw in ws:
            if isinstance(raw, bytes):  # file chunks: not interesting to a fake friend
                continue
            m = json.loads(raw)
            if m['t'] == 'live':
                state.update(m['set'])
                info.update(m.get('info', {}))
                ranges.update(m.get('ranges', {}))
                if not m.get('full'):
                    print('you changed:', '; '.join(m.get('info', {}).values()))

    threading.Thread(target=listen, daemon=True).start()
    send(t='hello', role='join', name=me, have=True, v=__import__('app').APP_VERSION)
    send(t='need_full')
    print('connected to', url, '- waiting for your set...')
    while not ranges:
        time.sleep(0.2)
    print('got your set: %d knobs. Watch Ableton!' % len(ranges))

    x, y = 0.5, 0.5

    def glide(tx, ty, secs, down=False):
        global x, y
        x0, y0, t0 = x, y, time.time()
        while True:
            p = min(1, (time.time() - t0) / secs)
            e = ease(p)
            x, y = x0 + (tx - x0) * e, y0 + (ty - y0) * e
            send(t='cur', name=me, x=x, y=y, down=down)
            if p >= 1:
                return
            time.sleep(1 / 60)

    while True:
        knobs = [k for k in ranges if isinstance(state.get(k), list) and state[k][0] != 'Device On']
        if random.random() < 0.15:
            key, kind = 's.tempo', 'tempo'
        elif random.random() < 0.1:
            key, kind = random.choice([k for k in state if k.endswith('.mute')] or knobs), 'mute'
        else:
            key, kind = random.choice(knobs), 'knob'
        where = info.get(key, key).rsplit(':', 1)[0]
        glide(random.uniform(.1, .9), random.uniform(.15, .9), random.uniform(.6, 1.2))
        send(t='live', name=me, ops=[], set={'v.sel': where}, info={})
        time.sleep(0.25)
        send(t='cur', name=me, x=x, y=y, down=True)  # click
        if kind == 'knob':
            lo, hi = ranges[key]
            start, goal = state[key][1], random.uniform(lo, hi)
            y0 = y
            for i in range(1, 25):  # drag the knob: mouse moves up/down while the value follows
                v = start + (goal - start) * ease(i / 24)
                state[key] = [state[key][0], v]
                glide(x, y0 - 0.04 * (v - start) / ((hi - lo) or 1), 0.03, down=True)
                send(t='live', name=me, ops=[], set={key: state[key]}, info={key: '%s: %.2f' % (where, v)})
        elif kind == 'tempo':
            state[key] = round(random.uniform(90, 150))
            send(t='live', name=me, ops=[], set={key: float(state[key])}, info={key: 'Song › Tempo: %d' % state[key]})
        else:
            state[key] = not state.get(key)
            send(t='live', name=me, ops=[], set={key: state[key]}, info={key: '%s: %s' % (where, state[key])})
        time.sleep(0.1)
        send(t='cur', name=me, x=x, y=y, down=False)  # release
        print('changed', where)
        roll = random.random()
        if roll < 0.12:  # right-click somewhere
            glide(random.uniform(.1, .9), random.uniform(.15, .9), 0.7)
            send(t='cur', name=me, x=x, y=y, rdown=True)
            time.sleep(0.15)
            send(t='cur', name=me, x=x, y=y, rdown=False)
        elif roll < 0.2:  # wander off to think (cursor goes idle after 6s)
            print('thinking...')
            time.sleep(8)
        time.sleep(random.uniform(0.6, 1.8))
