# Where things are inside Ableton's window, read from its screen-reader (accessibility) tree.
# read(hwnd_or_pid) -> {'win': rect, 'scale': px per Ableton UI unit, 'arr': rect, 'tl': rect,
#                       'lanes': [{'p': path, 'o': n, 'lo': n, 'top': y, 'h': h, 'pinned': bool}]} or None
# Rects are (left, top, right, bottom) in screen pixels (points on Mac). Lanes include tracks scrolled out of view.
import re
import sys

BASE_CONTROL_H = 19.0  # Ableton's control bar height at 100% zoom; ratio gives the UI scale


STATES = r'(, (Armed|Soloed|Muted|Selected|Frozen|Folded|Unfolded|Deactivated))+$'


def norm(name):
    """Same track name on Windows and Mac: the Mac doubles the return letter ('A-A-Reverb') and appends states
    (', Armed'); Live's automatic track numbers ('5-Bass', '6 Bass') differ once the track lists differ."""
    name = re.sub(STATES, '', name)
    name = re.sub(r'^([A-L])-(?=\1-)', '', name)
    return re.sub(r'^\d+[- ]', '', name)


def head_h(lanes, ln):
    """Height of a lane's own row: for a group (whose rect wraps its tracks on Windows) just its header."""
    kids = [o['top'] for o in lanes if len(o['p']) > len(ln['p']) and o['p'][:len(ln['p'])] == ln['p']]
    return min(kids) - ln['top'] if kids and min(kids) > ln['top'] else ln['h']


def beats(label):
    """'17, Arrangement Loop End' / '5.3.2, ...' -> beats from the song start.
    ponytail: assumes 4/4; a set with other time signatures lands a little off left/right."""
    pos = [float(x) for x in label.split(',')[0].strip().split('.')] + [1.0, 1.0]
    return (pos[0] - 1) * 4 + (pos[1] - 1) + (pos[2] - 1) / 4


def brace(kids):
    """Loop brace markers [(name, rect)] -> (x, beat, px per beat): which beat sits where, at any zoom/scroll."""
    pts = {}
    for name, r in kids:
        for end in ('Loop Start', 'Loop End'):
            if name.endswith(end) and r:
                try:  # the handles sit inside the brace: start's left edge and end's right edge are the bar lines
                    pts[end] = (r[0] if end == 'Loop Start' else r[2], beats(name))
                except ValueError:
                    pass
    if len(pts) < 2:
        return None
    (x0, b0), (x1, b1) = pts['Loop Start'], pts['Loop End']
    if b1 <= b0 or x1 <= x0:
        return None
    return x0, b0, (x1 - x0) / (b1 - b0)


def _finish(win, panes, arr, tl, items, heads=None, devs=(), beat=None):
    """items: [(path, top, h, depth)] in track order. panes: {name: rect} of the window's main areas."""
    if not win:
        return None
    merged = []
    for it in items:  # the Mac lists a track's lanes as rows of their own: they belong to the track above
        if it[0][-1].endswith('Lane Header'):
            if merged:
                p, top, _, d = merged[-1]
                merged[-1] = (p, top, max(it[1] + it[2] - top, 1), d)
            continue
        merged.append(it)
    items = merged
    if tl is None and arr and heads:  # Mac has no 'Timeline' element: the lanes sit left of the track headers
        tl = (arr[0], heads[1], heads[0], heads[3])
    lanes, full, leaf = [], {}, {}
    # Returns + Main are pinned to the bottom: Main is the last top-level row, returns ('A-Reverb') right before it.
    top_level = [i for i, it in enumerate(items) if it[3] == 0]
    pinned_from = len(items)
    if top_level and items[top_level[-1]][0][-1] in ('Main', 'Master'):
        k = len(top_level) - 1
        while k > 0 and re.match(r'^[A-L]-', items[top_level[k - 1]][0][-1]):
            k -= 1
        pinned_from = top_level[k]
    for i, (path, top, h, _) in enumerate(items):
        o = full.get(path, 0)
        lo = leaf.get(norm(path[-1]), 0)
        full[path], leaf[norm(path[-1])] = o + 1, lo + 1
        lanes.append({'p': path, 'o': o, 'lo': lo, 'top': top, 'h': h, 'pinned': i >= pinned_from})
    pinned_top = min([ln['top'] for ln in lanes if ln['pinned']] or [tl[3] if tl else 0])
    control = panes.get('Control')
    return {'win': win, 'scale': (control[3] - control[1]) / BASE_CONTROL_H if control else 1.0,
            'arr': arr, 'tl': tl, 'heads': heads, 'lanes': lanes, 'pinned_top': pinned_top, 'panes': panes,
            'devs': list(devs), 'beat': beat}  # devices in the bottom panel, left to right: [name, rect]


if sys.platform == 'win32':
    import comtypes
    import comtypes.client

    _uia = None

    def _init():
        global _uia, UIA
        comtypes.CoInitialize()
        comtypes.client.GetModule('UIAutomationCore.dll')
        from comtypes.gen import UIAutomationClient as UIA
        _uia = comtypes.client.CreateObject(UIA.CUIAutomation, interface=UIA.IUIAutomation)

    def _cache(el, scope):
        """Fetch el plus its children/subtree (name, rect, type) from Ableton in ONE round trip."""
        cr = _uia.CreateCacheRequest()
        for prop in (UIA.UIA_NamePropertyId, UIA.UIA_BoundingRectanglePropertyId, UIA.UIA_ControlTypePropertyId):
            cr.AddProperty(prop)
        cr.TreeScope = scope
        cr.TreeFilter = _uia.ControlViewCondition
        return el.BuildUpdatedCache(cr)

    def _kids(el):
        arr = el.GetCachedChildren()
        return [arr.GetElement(i) for i in range(arr.Length)] if arr else []

    def _rect(el):
        r = el.CachedBoundingRectangle
        return (r.left, r.top, r.right, r.bottom)

    def read(hwnd):
        if _uia is None:
            _init()
        CHILDREN, SUBTREE = 3, 7  # TreeScope_Element|Children, TreeScope_Subtree
        root = _cache(_uia.ElementFromHandle(hwnd), CHILDREN)
        arr = tl = heads = None
        items, panes, strips, devs = [], {}, [], []
        beat = None
        for el in _kids(root):
            name = el.CachedName
            panes[name] = _rect(el)
            if name == 'Device Detail':
                for d in _kids(_cache(el, CHILDREN)):
                    if d.CachedControlType == UIA.UIA_GroupControlTypeId:
                        devs.append([d.CachedName, _rect(d)])
            if name == 'Arrangement':
                arr = _rect(el)
                for sub in _kids(_cache(el, CHILDREN)):
                    sname = sub.CachedName
                    if sname.startswith('Timeline'):
                        tl = _rect(sub)
                    elif sname == 'Loop Brace':
                        beat = brace([(k.CachedName, _rect(k)) for k in _kids(_cache(sub, CHILDREN))])
                    elif sub.CachedControlType == UIA.UIA_GroupControlTypeId and sname not in (
                            'Arrangement Controls', 'Loop Brace'):
                        r = _rect(sub)  # a track's mixer strip: same top/height as its lane
                        strips.append(((sname,), r[1], r[3] - r[1], 0))
                    elif sname == 'Track Headers':
                        heads = _rect(sub)
                        def walk(node, path, depth):
                            for it in _kids(node):
                                if it.CachedControlType == UIA.UIA_TreeItemControlTypeId:
                                    r = _rect(it)
                                    p = path + (it.CachedName,)
                                    items.append((p, r[1], r[3] - r[1], depth))
                                    walk(it, p, depth + 1)
                        walk(_cache(sub, SUBTREE), (), 0)
        if len(strips) > len(items):  # Live sometimes stops listing track headers after the first group
            items = strips
        return _finish(_rect(root), panes, arr, tl, items, heads, devs, beat)

elif sys.platform == 'darwin':
    # ponytail: written against Live 12's Windows tree; the Mac (VoiceOver) tree is assumed to use the same names.
    # Needs Accessibility permission for whatever launched Python (Terminal). Anything missing -> None -> fallback.
    from ApplicationServices import (AXIsProcessTrustedWithOptions, AXUIElementCopyAttributeValue,
                                     AXUIElementCreateApplication, AXValueGetValue, kAXValueCGPointType,
                                     kAXValueCGSizeType)

    def trusted(prompt=False):
        return AXIsProcessTrustedWithOptions({'AXTrustedCheckOptionPrompt': prompt})

    def _attr(el, name):
        err, val = AXUIElementCopyAttributeValue(el, name, None)
        return None if err else val

    def _name(el):
        return _attr(el, 'AXTitle') or _attr(el, 'AXDescription') or ''

    def _rect(el):
        pos, size = _attr(el, 'AXPosition'), _attr(el, 'AXSize')
        if pos is None or size is None:
            return None
        _, pt = AXValueGetValue(pos, kAXValueCGPointType, None)
        _, sz = AXValueGetValue(size, kAXValueCGSizeType, None)
        return (pt.x, pt.y, pt.x + sz.width, pt.y + sz.height)

    def _kids(el):
        return _attr(el, 'AXChildren') or []

    PANES = ('Control', 'Browser', 'Arrangement', 'Session', 'Device Detail', 'Clip Detail', 'Status')

    def read(pid):
        # Every attribute is a round trip to Ableton, so never wander into the browser or device trees:
        # find the panes breadth-first without opening them, then open only Arrangement > Track Headers.
        if not trusted():
            return None
        app = AXUIElementCreateApplication(pid)
        win = _attr(app, 'AXMainWindow') or _attr(app, 'AXFocusedWindow')
        if win is None:
            return None
        panes, arr_el, dd_el, budget = {}, None, None, 300
        level = _kids(win)
        for _ in range(5):
            nxt = []
            for el in level:
                budget -= 1
                n = _name(el)
                if n in PANES:
                    r = _rect(el)
                    if r:
                        panes[n] = r
                    if n == 'Arrangement':
                        arr_el = el
                    if n == 'Device Detail':
                        dd_el = el
                elif budget > 0:
                    nxt.extend(_kids(el))
            level = nxt
            if not level or budget <= 0:
                break
        tl = heads = beat = None
        if arr_el is not None:
            level = _kids(arr_el)
            for _ in range(3):
                nxt = []
                for el in level:
                    n = _name(el)
                    if n == 'Track Headers':
                        heads = el
                    elif n.startswith('Timeline'):
                        tl = el
                    elif n == 'Loop Brace':
                        beat = brace([(_name(k), _rect(k)) for k in _kids(el)])
                    elif not n:  # only unnamed wrappers; named things are per-track mixer strips
                        nxt.extend(_kids(el))
                if heads is not None:
                    break
                level = nxt
        items = []
        hr = heads is not None and _rect(heads)
        if hr:
            width = hr[2] - hr[0]

            def rows(node, depth):
                for c in _kids(node):
                    n = _name(c)
                    if not n:
                        if depth < 2:
                            rows(c, depth + 1)  # wrapper around the rows
                        continue
                    if n.endswith('Title Bar'):
                        continue
                    r = _rect(c)
                    if r and r[3] - r[1] > 8 and r[2] - r[0] > 0.6 * width:  # a track row, not a button
                        items.append(((n,), r[1], r[3] - r[1], 0))  # the Mac lists group members flat
            rows(heads, 0)
        devs = []
        for d in (_kids(dd_el) if dd_el is not None else []):
            n, r = _name(d), _rect(d)
            if n and r and r[3] - r[1] > 40:  # device boxes, not the panel's small buttons
                devs.append([n, r])
        return _finish(_rect(win), panes, panes.get('Arrangement'), tl and _rect(tl), items, hr or None, devs, beat)

    def live_window():
        """(path of the open set or None, window title or None), from Live's main window."""
        import Quartz
        from urllib.parse import unquote, urlparse
        if not trusted():
            return None, None
        wins = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionAll, Quartz.kCGNullWindowID)
        for pid in {w['kCGWindowOwnerPID'] for w in wins if w.get('kCGWindowOwnerName') == 'Live'}:
            app = AXUIElementCreateApplication(pid)
            win = _attr(app, 'AXMainWindow') or _attr(app, 'AXFocusedWindow')
            if win is not None:
                doc = _attr(win, 'AXDocument')
                path = unquote(urlparse(str(doc)).path) if doc else None
                return path, _attr(win, 'AXTitle')
        return None, None

else:
    def read(_):
        return None


if __name__ == '__main__':  # quick look: python layout.py
    import json
    if sys.platform == 'win32':
        import app
        hwnd, _ = app.ableton_window()
        L = read(hwnd)
    else:
        import Quartz
        wins = Quartz.CGWindowListCopyWindowInfo(Quartz.kCGWindowListOptionOnScreenOnly, Quartz.kCGNullWindowID)
        pid = next(w['kCGWindowOwnerPID'] for w in wins if w.get('kCGWindowOwnerName') == 'Live')
        if not trusted(True):
            print('Allow Terminal in System Settings > Privacy & Security > Accessibility, then run again.')
        L = read(pid)
    t0 = __import__('time').time()
    L = read(hwnd if sys.platform == 'win32' else pid)
    print('read took %d ms' % ((__import__('time').time() - t0) * 1000))
    if L:
        lanes = L.pop('lanes')
        print(json.dumps(L, default=str, indent=1))
        for ln in lanes:
            print('  ' * (len(ln['p']) - 1), ln['p'][-1], int(ln['top']), int(ln['h']), 'PINNED' if ln['pinned'] else '')
    else:
        print('No layout (is Ableton open, in front, and allowed?)')
