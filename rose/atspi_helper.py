#!/usr/bin/python3
"""AT-SPI helper, run with the *system* Python (which has python3-gi + Atspi). ROSE's own venv calls
it as a subprocess: reads a JSON request on stdin, prints a JSON reply. With `--serve` it stays up and
answers one JSON request per line (ROSE keeps one running to skip start-up cost on every call).

Requests:
  {"op": "apps"}
  {"op": "list", "window": "...", "max": 150}           -> actionable elements with ids
  {"op": "read", "window": "...", "max_chars": 6000}    -> visible text
  {"op": "read", "window": "...", "element": "#0.3"}    -> one element: role, name, value, states
  {"op": "click", "window": "...", "element": "Send"}   -> do the element's default action
  {"op": "set_text", "window": "...", "element": "...", "text": "..."}  -> set + read the value back
  {"op": "focus", "window": "...", "element": "..."}    -> grab focus, report whether it took
  {"op": "focused", "window": "", "expect": "..."}      -> focused element of the active window;
                                                           with `expect`, whether it contains that text
  {"op": "here", "chars": 240}                          -> active window + focused element: role, name,
                                                           screen box, text around the caret, selection
  {"op": "census", "limit": 40}                         -> every app: pid, window count, node count
  {"op": "names", "all": false, "containers": false}    -> names of the showing elements (index = position)
  {"op": "locate", "gen": 3, "idx": [4, 17]}            -> role and screen box, now, of those elements

Speed: every D-Bus call costs the app ~40 us, so the calls are what counts. `showing()` gets all visible elements
in ONE call (Collection.GetMatches runs inside the app) instead of a walk with several calls per element, and
names + locate read positions only for the elements that matched.
"""

import json
import re
import sys
import time

import gi

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi  # noqa: E402

ACTIONABLE = {"push button", "toggle button", "check box", "radio button", "menu item", "check menu item",
              "radio menu item", "link", "entry", "text", "password text", "combo box", "spin button",
              "page tab", "list item", "tree item", "table cell", "slider", "button", "toggle switch"}
TEXTUAL = {"entry", "text", "password text", "spin button", "combo box", "terminal", "document text",
           "paragraph", "editbar"}
SECRET = {"password text"}  # never return what's in these

# Never query the compositor's own accessibility tree. Walking gnome-shell's stage (panel, dash, menus)
# makes its atk-bridge hold references to St actors; when the shell later disposes those actors, the
# bridge's lease expiry unrefs freed memory and gnome-shell segfaults (libatk-bridge -> g_object_unref).
# On X11 that ends the whole session ("Oh no! Something has gone wrong", log in again).
SKIP_APPS = {"gnome-shell", "mutter-x11-frames"}


def _apps(desk):
    """Accessible applications on the desktop, minus the compositor (see SKIP_APPS)."""
    for i in range(desk.get_child_count()):
        app = desk.get_child_at_index(i)
        if app is not None and _name(app).lower() not in SKIP_APPS:
            yield app


def _no_positions(app):
    """GTK 4 can't say where its elements are: every screen position is 0,0 and the window ones miss the padding.
    Such an app counts as having no boxes, so the caller finds the target with OCR instead of clicking a corner."""
    try:
        return app.get_toolkit_name().upper() == "GTK" and app.get_toolkit_version().startswith("4.")
    except Exception:
        return False


def _role(a):
    try:
        return a.get_role_name()
    except Exception:
        return "?"


def _name(a):
    try:
        return (a.get_name() or "").strip()
    except Exception:
        return ""


def _states(a):
    try:
        s = a.get_state_set()
        return {k: s.contains(v) for k, v in (("enabled", Atspi.StateType.ENABLED), ("showing", Atspi.StateType.SHOWING),
                                             ("focused", Atspi.StateType.FOCUSED), ("checked", Atspi.StateType.CHECKED),
                                             ("active", Atspi.StateType.ACTIVE), ("editable", Atspi.StateType.EDITABLE))}
    except Exception:
        return {}


def _text(a, limit=20000, around_caret=False):
    """Text contents of an element with a Text interface ('' if none). Long texts are cut to `limit`
    chars: around the caret when asked (where typing just happened), else the end (terminals)."""
    try:
        if a.get_text_iface() is None:
            return ""
        n = Atspi.Text.get_character_count(a)
        if n <= limit:
            return (Atspi.Text.get_text(a, 0, n) or "").replace("\ufffc", "")  # U+FFFC = embedded child
        start = max(0, n - limit)
        if around_caret:
            try:
                c = Atspi.Text.get_caret_offset(a)
                if c >= 0:
                    start = max(0, min(c - limit // 2, n - limit))
            except Exception:
                pass
        return (Atspi.Text.get_text(a, start, start + limit) or "").replace("\ufffc", "")
    except Exception:
        return ""


def _describe(path, n, value_chars=2000):
    """role/name/value/states of one element, for read-back checks. Never returns secret values."""
    r = _role(n)
    st = _states(n)
    d = {"id": "#" + path if path is not None else None, "role": r, "name": _name(n)[:120],
         "focused": bool(st.get("focused")), "enabled": st.get("enabled", True)}
    if st.get("checked"):
        d["checked"] = True
    if r in SECRET:
        d["value"] = "(hidden: password field)"
    else:
        v = _text(n, around_caret=True)
        if v:
            d["value"] = v if len(v) <= value_chars else v[:value_chars] + f"... ({len(v)} chars)"
    return d


def find_window(query):
    q = (query or "").lower()
    desk = Atspi.get_desktop(0)
    best = None
    empty_match = None  # an app that matches but exposes no window (yet)
    for app in _apps(desk):
        appname = _name(app).lower()
        if q and (q == appname or q in appname) and app.get_child_count() == 0:
            empty_match = _name(app)
        for j in range(app.get_child_count()):
            w = app.get_child_at_index(j)
            if w is None:
                continue
            title = _name(w).lower()
            if q and (q in title or q == appname or q in appname):
                st = _states(w)
                if best is None or st.get("showing"):
                    best = (w, _name(app), _name(w))
    if best is None and empty_match:
        # Chromium/Electron build their tree lazily: right after start (or before the window was used) the app
        # is registered with no windows. The caller retries for a few seconds.
        raise LookupError(f"NOT_READY: '{empty_match}' is running but its window isn't in the accessibility tree yet.")
    if best is None:
        raise LookupError(f"No accessible window matches '{query}'. Apps: " +
                          ", ".join(sorted({_name(a) for a in _apps(desk)} - {""})))
    return best


def walk(node, path, out, limit, depth=0, visible_only=False):
    """Depth-first (path, element) pairs. visible_only skips the subtrees of elements that aren't
    showing (hidden tabs, collapsed panels): about half of a big Electron tree, never listed anyway."""
    if len(out) >= limit or depth > 40:
        return
    try:
        n = node.get_child_count()
    except Exception:
        return
    for i in range(min(n, 400)):
        try:
            c = node.get_child_at_index(i)
        except Exception:
            continue
        if c is None:
            continue
        p = f"{path}.{i}" if path else str(i)
        out.append((p, c))
        if visible_only and not _states(c).get("showing", True):
            continue
        walk(c, p, out, limit, depth + 1, visible_only)


# Unnamed layout boxes. Left out of the first name lookup: they are half of a web page's elements, and a named one
# only repeats the label of the control inside it.
CONTAINERS = ("section", "panel", "filler", "table row", "document web", "document frame", "scroll pane",
              "split pane", "layered pane", "internal frame", "landmark", "table", "list", "tree", "frame")
_ROLE_IDS = {}


def _role_ids(names):
    """AT-SPI role numbers for role names (looked up once)."""
    if not _ROLE_IDS:
        for i in range(int(Atspi.Role.LAST_DEFINED)):
            try:
                _ROLE_IDS.setdefault(Atspi.role_get_name(Atspi.Role(i)), Atspi.Role(i))
            except Exception:
                continue
    return [_ROLE_IDS[n] for n in names if n in _ROLE_IDS]


def matches(w, roles=(), exclude=(), showing=True, limit=5000):
    """Elements under `w` in document order from one Collection.GetMatches call, or None when the app doesn't
    support it (the caller walks the tree). roles: only these; exclude: none of these."""
    T = Atspi.CollectionMatchType
    try:
        if w.get_collection_iface() is None:
            return None
        ids = _role_ids(roles or exclude)
        states = Atspi.StateSet.new([Atspi.StateType.SHOWING] if showing else [])
        rule = Atspi.MatchRule.new(states, T.ALL, {}, T.ALL, ids, T.NONE if exclude else (T.ANY if ids else T.ALL),
                                   [], T.ALL, False)
        got = Atspi.Collection.get_matches(w, rule, Atspi.CollectionSortOrder.CANONICAL, limit, True)
        return [n for n in got if n is not None]
    except Exception:
        return None


def showing(w, exclude=()):
    """Every visible element of a window. GetMatches; a tree walk when that isn't supported or finds nothing (some
    toolkits answer it with an empty list)."""
    got = matches(w, exclude=exclude)
    if got:
        return got
    nodes = []
    walk(w, "", nodes, 4000, visible_only=True)
    return [n for _, n in nodes if _states(n).get("showing", True) and not (exclude and _role(n) in exclude)]


def path_of(root, node):
    """The '0.3.1' path of `node` under `root` (as walk builds it), or None if it isn't there."""
    parts = []
    try:
        while node is not None and node != root:
            if len(parts) > 60:
                return None
            parts.append(str(node.get_index_in_parent()))
            node = node.get_parent()
    except Exception:
        return None
    return ".".join(reversed(parts)) if node is not None and parts and "-1" not in parts else None


def by_path(root, path):
    node = root
    for part in path.split("."):
        node = node.get_child_at_index(int(part))
        if node is None:
            raise LookupError(f"Element {path} is gone (window changed?). List again.")
    return node


def resolve(root, element, any_role=False):
    """element = an id from `list` (e.g. #0.3.1) or (part of) the element's name."""
    if element.startswith("#"):
        path = element[1:]
        if not path or not all(p.isdigit() for p in path.split(".")):
            raise LookupError(f"Bad element id '{element}'.")
        return path, by_path(root, path)
    e = element.lower().strip()
    # Fast path: exactly one visible control with exactly this name. Anything else (part of a name, several,
    # hidden ones) goes through the full search below, so ambiguity is judged as before.
    if e and not any_role:
        same = [n for n in matches(root, roles=ACTIONABLE | TEXTUAL) or () if _name(n).lower() == e]
        if len(same) == 1:
            path = path_of(root, same[0])
            if path is not None:
                return path, same[0]
    nodes = []
    walk(root, "", nodes, 5000)
    ok_role = (lambda n: True) if any_role else (lambda n: _role(n) in ACTIONABLE or _role(n) in TEXTUAL)
    exact = [(p, n) for p, n in nodes if _name(n).lower() == e and ok_role(n)]
    part = [(p, n) for p, n in nodes if e in _name(n).lower() and ok_role(n)]
    hits = exact or part
    hits = [h for h in hits if _states(h[1]).get("showing", True)] or hits
    if not hits:
        raise LookupError(f"No element named '{element}'. Use ui_list to see what's there.")
    if len(hits) > 1 and not exact:
        raise LookupError(f"'{element}' matches several: " + "; ".join(f"{p} {_role(n)} '{_name(n)}'" for p, n in hits[:8]))
    return hits[0]


def do_list(req):
    w, app, title = find_window(req["window"])
    nodes = []
    walk(w, "", nodes, 4000, visible_only=True)
    items = []
    for p, n in nodes:
        r = _role(n)
        nm = _name(n)
        if r in ACTIONABLE and (nm or r in TEXTUAL):
            st = _states(n)
            if not st.get("showing", True):
                continue
            item = {"id": "#" + p, "role": r, "name": nm[:80]}
            if not st.get("enabled", True):
                item["disabled"] = True
            if st.get("checked"):
                item["checked"] = True
            if st.get("focused"):
                item["focused"] = True
            if r in TEXTUAL and r not in SECRET:
                v = _text(n, limit=200, around_caret=True).strip()
                if v:
                    item["value"] = v[:80]
            items.append(item)
            if len(items) >= req.get("max", 150):
                break
    return {"app": app, "window": title, "elements": items}


def do_read(req):
    w, app, title = find_window(req["window"])
    if req.get("element"):
        path, n = resolve(w, req["element"], any_role=True)
        return {"app": app, "window": title, "window_active": bool(_states(w).get("active")),
                "element": _describe(path, n, value_chars=req.get("max_chars", 6000))}
    nodes = []
    walk(w, "", nodes, 4000)
    compact = req.get("compact", True)
    parts, total, seen_labels, recent = [], 0, set(), ""
    for _, n in nodes:
        if not _states(n).get("showing", True):
            continue
        role = _role(n)
        t = "" if role in SECRET else _text(n, limit=2000)
        t = (t or _name(n)).strip()
        if compact and t:
            t = _compact_text(t, role, title, seen_labels)
            flat = " ".join(t.split())
            if flat and flat in recent:  # a child repeating its parent's text (Chromium/Electron)
                continue
            recent = (recent + " " + flat)[-RECENT_CHARS:]
        if t and (not parts or parts[-1] != t):
            parts.append(t)
            total += len(t)
            if total > req.get("max_chars", 6000):
                break
    return {"app": app, "window": title, "text": "\n".join(parts)}


# Token diet for read: UI chrome adds nothing a model needs to read a window (title-bar buttons, the title
# again, icon-font glyphs, "(Ctrl+Shift+E)" hints, the same "Close (Ctrl+W)" / "Tab actions" label once per tab,
# containers repeating their children's labels).
LABEL_ROLES = {"push button", "button", "toggle button", "menu item", "menu", "check menu item", "radio menu item",
               "page tab", "tool bar", "split button", "combo box", "check box", "radio button", "tool tip",
               "panel", "filler", "page tab list", "menu bar", "status bar", "section", "static", "image",
               "landmark", "internal frame", "article", "icon"}
LABEL_MAX = 80  # longer text is content, never deduplicated
RECENT_CHARS = 800  # text this close behind that repeats is dropped
TOOLTIP_ROLES = {"push button", "button", "status bar", "tool tip"}  # long names here are tooltips: cut
TOOLTIP_MAX = 100
TITLEBAR = {"minimise", "minimize", "maximise", "maximize", "restore", "close"}
_SHORTCUT = re.compile(r"\s*\((?:Ctrl|Alt|Shift|Super|Meta|Cmd|Command|F\d{1,2}\b)[^()\n]{0,30}\)")
_MARKUP = re.compile(r"\]\(command:|<(?:td|span|table|a href)\b|&nbsp;")  # status-bar tooltips: HTML/markdown
_PUA = re.compile("[\ue000-\uf8ff\u200b\ufffc]")  # icon-font glyphs (codicons, Font Awesome), zero-width


def _compact_text(t, role, title, seen_labels):
    """One node's text with chrome removed ('' = drop it). Long or multi-line text (documents, terminals,
    paragraphs) only loses blank lines and icon glyphs; short labels also lose shortcut hints and repeats."""
    lines = [_PUA.sub("", ln).strip() for ln in t.splitlines()]
    t = "\n".join(ln for ln in lines if ln)
    if not t or t == title or role == "separator" or not any(ch.isalnum() for ch in t):
        return ""
    if (role in TOOLTIP_ROLES or _MARKUP.search(t)) and len(t) > TOOLTIP_MAX:
        t = t.split("\n", 1)[0][:TOOLTIP_MAX].rstrip() + "…"
    if role in LABEL_ROLES and "\n" not in t and len(t) <= LABEL_MAX:
        t = _SHORTCUT.sub("", t).strip()
        half = len(t) // 2  # "X - 1 requires restart X - 1 requires restart": one label said twice
        if len(t) % 2 == 1 and t[:half] == t[half + 1:]:
            t = t[:half]
        low = t.lower()
        if not t or low in seen_labels or (role in ("push button", "button") and low in TITLEBAR and not seen_labels):
            return ""
        seen_labels.add(low)
    return t


def do_click(req):
    w, app, title = find_window(req["window"])
    path, n = resolve(w, req["element"])
    try:
        act = n.get_action_iface() if hasattr(n, "get_action_iface") else None
        count = Atspi.Action.get_n_actions(n) if act is not None else 0
    except Exception:
        count = 0
    if count:
        names = [Atspi.Action.get_action_name(n, i) for i in range(count)]
        idx = next((i for i, a in enumerate(names) if a in ("click", "press", "activate", "jump", "toggle")), 0)
        Atspi.Action.do_action(n, idx)
        return {"done": f"{names[idx]} on {_role(n)} '{_name(n)}' ({path}) in {title}"}
    ext = n.get_extents(Atspi.CoordType.SCREEN)
    if ext.width <= 0 or _no_positions(n.get_application()):
        raise LookupError("Element has no action and no position; can't click it.")
    return {"click_at": [ext.x + ext.width // 2, ext.y + ext.height // 2], "element": f"{_role(n)} '{_name(n)}' ({path})"}


def _grab_focus(n):
    try:
        Atspi.Component.grab_focus(n)
    except Exception:
        pass
    time.sleep(0.1)
    return bool(_states(n).get("focused"))


def do_set_text(req):
    w, app, title = find_window(req["window"])
    path, n = resolve(w, req["element"])
    focused = _grab_focus(n)
    base = {"id": "#" + path, "element": f"{_role(n)} '{_name(n)}' ({path})", "window": title, "app": app}
    try:
        if n.get_editable_text_iface() is not None and Atspi.EditableText.set_text_contents(n, req["text"]):
            time.sleep(0.1)
            back = _describe(path, n, value_chars=len(req["text"]) + 200)
            return {**base, "done": f"set text of {base['element']}", "readback": back}
    except Exception:
        pass
    # No editable-text interface (common in Electron): the caller types via xdotool, after checking
    # that this element really has keyboard focus.
    return {**base, "focused_for_typing": base["element"], "focused": focused}


def do_focus(req):
    w, app, title = find_window(req["window"])
    path, n = resolve(w, req["element"])
    return {"id": "#" + path, "window": title, "app": app, "window_active": bool(_states(w).get("active")),
            "focused": _grab_focus(n)}


def _active_windows(query=""):
    q = (query or "").lower()
    desk = Atspi.get_desktop(0)
    for app in _apps(desk):
        for j in range(app.get_child_count()):
            w = app.get_child_at_index(j)
            if w is None:
                continue
            if q:
                if q in _name(w).lower() or q in _name(app).lower():
                    yield app, w
            elif _states(w).get("active"):
                yield app, w


_LAST_FOCUS = {}  # window -> (path, element): the last focused element found, checked first next time


def find_focused(w, limit=6000):
    """(path, element) with keyboard focus inside window `w`, or None. The last hit is re-checked first
    (O(1) while focus stays put); otherwise a depth-first search over showing elements that stops at the
    first focused one (was: list up to 6000 nodes, then scan)."""
    key = hash(w)
    hit = _LAST_FOCUS.get(key)
    if hit is not None:
        st = _states(hit[1])
        if st.get("focused") and st.get("showing", True):
            return hit
    seen = [0]

    def dfs(node, path, depth):
        if seen[0] >= limit or depth > 40:
            return None
        try:
            n = node.get_child_count()
        except Exception:
            return None
        for i in range(min(n, 400)):
            try:
                c = node.get_child_at_index(i)
            except Exception:
                continue
            if c is None:
                continue
            seen[0] += 1
            st = _states(c)
            if not st.get("showing", True):
                continue  # hidden subtree: focus can't be in there
            p = f"{path}.{i}" if path else str(i)
            if st.get("focused"):
                return p, c
            r = dfs(c, p, depth + 1)
            if r is not None:
                return r
        return None

    found = dfs(w, "", 0)
    if len(_LAST_FOCUS) > 64:
        _LAST_FOCUS.clear()
    if found is not None:
        _LAST_FOCUS[key] = found
    return found


def do_focused(req):
    """The element that has keyboard focus in the active window (or in `window`), for read-back."""
    for app, w in _active_windows(req.get("window", "")):
        hit = find_focused(w)
        for p, n in [hit] if hit else []:
            st = _states(n)
            if st.get("focused") and st.get("showing", True):
                d = _describe(p, n, value_chars=0)  # value not returned by default
                d.pop("value", None)
                d["editable"] = bool(st.get("editable")) or _role(n) in TEXTUAL
                out = {"app": _name(app), "window": _name(w), "window_active": bool(_states(w).get("active")),
                       "element": d}
                exp = req.get("expect")
                if exp is not None:
                    if _role(n) in SECRET:
                        out["contains"] = None
                    else:
                        hay = " ".join(_text(n, limit=max(20000, len(exp) * 4), around_caret=True).split())
                        out["contains"] = " ".join(exp.split()) in hay
                        out["has_text"] = n.get_text_iface() is not None
                return out
        return {"app": _name(app), "window": _name(w), "window_active": bool(_states(w).get("active")),
                "element": None}
    return {"app": None, "window": None, "element": None}


def _caret_text(n, chars):
    """Text around the caret ('|' marks it), about chars*2/3 before and chars/3 after; '' without a Text iface."""
    try:
        if n.get_text_iface() is None:
            return ""
        total = Atspi.Text.get_character_count(n)
        c = Atspi.Text.get_caret_offset(n)
        if c < 0 or c > total:
            c = total
        a, b = max(0, c - chars * 2 // 3), min(total, c + chars // 3)
        before = (Atspi.Text.get_text(n, a, c) or "").replace("\ufffc", "")
        after = (Atspi.Text.get_text(n, c, b) or "").replace("\ufffc", "")
        return ("…" if a > 0 else "") + before + "|" + after + ("…" if b < total else "")
    except Exception:
        return ""


def _selection(n, chars):
    try:
        if n.get_text_iface() is None or Atspi.Text.get_n_selections(n) < 1:
            return ""
        r = Atspi.Text.get_selection(n, 0)
        if r.end_offset <= r.start_offset:
            return ""
        t = Atspi.Text.get_text(n, r.start_offset, min(r.end_offset, r.start_offset + chars)) or ""
        return t + ("…" if r.end_offset - r.start_offset > chars else "")
    except Exception:
        return ""


def do_here(req):
    """Where the user is working: the active window and its focused element (role, name, screen box, text
    around the caret and the selection). Password fields: role only, never their text."""
    chars = max(40, min(int(req.get("chars", 240)), 2000))
    for app, w in _active_windows(""):
        out = {"app": _name(app), "window": _name(w)}
        hit = find_focused(w)
        if hit is None:
            return out
        p, n = hit
        role = _role(n)
        el = {"id": "#" + p, "role": role, "name": _name(n)[:120]}
        try:
            ext = n.get_extents(Atspi.CoordType.SCREEN)
            if ext.width > 0 and ext.height > 0:
                el.update(x=ext.x, y=ext.y, w=ext.width, h=ext.height)
        except Exception:
            pass
        if role in SECRET:
            el["secret"] = True
        else:
            t = _caret_text(n, chars)
            if t.strip("|…"):
                el["caret"] = t
            sel = _selection(n, chars)
            if sel.strip():
                el["selection"] = sel
        out["element"] = el
        return out
    return {}


def _contains(n, x, y):
    try:
        e = n.get_extents(Atspi.CoordType.SCREEN)
        return e.width > 0 and e.height > 0 and e.x <= x < e.x + e.width and e.y <= y < e.y + e.height
    except Exception:
        return False


def do_at(req):
    """The deepest element at screen point (x, y): the active window first, then other showing windows.
    Password fields: role only."""
    x, y = int(req["x"]), int(req["y"])
    desk = Atspi.get_desktop(0)
    wins = []
    for app in _apps(desk):
        for j in range(app.get_child_count()):
            w = app.get_child_at_index(j)
            if w is not None and _states(w).get("showing") and _contains(w, x, y):
                wins.append((not _states(w).get("active"), app, w))
    wins.sort(key=lambda t: t[0])
    for _, app, w in wins:
        node, depth = w, 0
        while depth < 40:
            try:
                child = node.get_accessible_at_point(x, y, Atspi.CoordType.SCREEN)
            except Exception:
                child = None
            if child is None or child == node:
                break
            node, depth = child, depth + 1
        if node is w:
            continue
        el = {"role": _role(node), "name": _name(node)[:120]}
        try:
            e = node.get_extents(Atspi.CoordType.SCREEN)
            el.update(x=e.x, y=e.y, w=e.width, h=e.height)
        except Exception:
            pass
        if el["role"] not in SECRET:
            t = _text(node, limit=200)
            if t.strip() and t.strip() != el["name"]:
                el["text"] = " ".join(t.split())[:200]
        el["actionable"] = el["role"] in ACTIONABLE
        return {"app": _name(app), "window": _name(w), "element": el}
    return {"element": None}


def _target_windows(req):
    """[(app, window)]: every window on screen with "all", else the active one (or `window`)."""
    if not req.get("all"):
        return list(_active_windows(req.get("window", "")))[:1]
    wins = []
    for app in _apps(Atspi.get_desktop(0)):
        for j in range(app.get_child_count()):
            w = app.get_child_at_index(j)
            if w is not None and _states(w).get("showing"):  # not minimized, e.g. a player on the other monitor
                wins.append((app, w))
    return wins


def do_boxes(req):
    """Named, showing elements of the active window (or `window`) with their screen centre (marks, Jarvis)."""
    out = []
    for app, w in _target_windows(req):
        out += _boxes_of(app, w, req.get("unnamed", False))
    return {"elements": out}


def _box(n):
    """(centre x, centre y, w, h) on screen, or None for something too small to click."""
    try:
        e = n.get_extents(Atspi.CoordType.SCREEN)
    except Exception:
        return None
    if e.width < 4 or e.height < 4:
        return None
    return e.x + e.width // 2, e.y + e.height // 2, e.width, e.height


def _boxes_of(app, w, unnamed=False):
    title = _name(w)[:60]
    out = []
    if _no_positions(app):
        return out
    for n in showing(w):
        nm = _name(n)
        if len(nm) > 120 or (not nm and not unnamed):
            continue
        role = _role(n)
        if not nm and role not in ACTIONABLE:
            continue
        b = _box(n)
        if b is not None:
            out.append({"role": role, "name": nm, "x": b[0], "y": b[1], "w": b[2], "h": b[3],
                        "actionable": role in ACTIONABLE, "window": title})
    return out


_NAMED = {"gen": 0, "nodes": []}  # the elements of the last `names` reply, for `locate`


def do_names(req):
    """Names of the visible elements of the active window (or all windows), by index. The caller picks the ones it
    wants and asks `locate` for just those. containers=true: layout boxes as well."""
    names, nodes, wins = [], [], []
    for app, w in _target_windows(req):
        if _no_positions(app):
            continue
        k = len(wins)
        wins.append(_name(w)[:60])
        for n in showing(w, exclude=() if req.get("containers") else CONTAINERS):
            nm = _name(n)
            if nm and len(nm) <= 120:
                names.append(nm)
                nodes.append((n, k))
    _NAMED.update(gen=_NAMED["gen"] + 1, nodes=nodes, wins=wins)
    return {"gen": _NAMED["gen"], "names": names}


def do_locate(req):
    """Role and current screen box of elements from the last `names` reply (gone or hidden ones are left out)."""
    if req.get("gen") != _NAMED["gen"]:
        raise LookupError("STALE: the element list was replaced; ask for names again.")
    out = []
    for i in req["idx"]:
        n, k = _NAMED["nodes"][i]
        b = _box(n)
        if b is None or not _states(n).get("showing", False):
            continue
        role = _role(n)
        out.append({"i": i, "role": role, "name": _name(n), "x": b[0], "y": b[1], "w": b[2], "h": b[3],
                    "actionable": role in ACTIONABLE, "window": _NAMED["wins"][k]})
    return {"elements": out}


def _count(node, limit, depth=0):
    """Accessible nodes under `node` (itself included), stopping at `limit`; cheap and bounded."""
    c = 1
    if depth > 12:
        return c
    try:
        k = node.get_child_count()
    except Exception:
        return c
    for i in range(min(k, 50)):
        if c >= limit:
            break
        ch = node.get_child_at_index(i)
        if ch is not None:
            c += _count(ch, limit - c, depth + 1)
    return c


def do_census(req):
    """Every accessible app: name, pid, window count and node count (capped at `limit`): a11y doctor."""
    limit = max(5, min(int(req.get("limit", 40)), 200))
    out = []
    for app in _apps(Atspi.get_desktop(0)):
        try:
            pid = app.get_process_id()
        except Exception:
            pid = 0
        try:
            wins = app.get_child_count()
        except Exception:
            wins = 0
        out.append({"app": _name(app), "pid": pid, "windows": wins, "nodes": _count(app, limit)})
    return {"apps": out}


OPS = {"list": do_list, "read": do_read, "click": do_click, "set_text": do_set_text, "focus": do_focus,
       "focused": do_focused, "boxes": do_boxes, "names": do_names, "locate": do_locate, "here": do_here, "at": do_at, "census": do_census}


def handle(req):
    try:
        return json.dumps({"ok": True, **OPS[req["op"]](req)})
    except Exception as e:
        return json.dumps({"ok": False, "error": f"{e}"})


def serve():
    """Long-lived mode (`--serve`): one JSON request per stdin line, one JSON reply per stdout line.
    Saves the interpreter + gi start-up and the app enumeration on every call. Pending AT-SPI events are
    dispatched before each request so the client-side cache follows the live UI."""
    from gi.repository import GLib

    ctx = GLib.MainContext.default()
    for line in sys.stdin:
        if not line.strip():
            continue
        while ctx.pending():
            ctx.iteration(False)
        try:
            req = json.loads(line)
        except ValueError as e:
            print(json.dumps({"ok": False, "error": f"bad request: {e}"}), flush=True)
            continue
        print(handle(req), flush=True)


def main():
    if "--serve" in sys.argv[1:]:
        serve()
    else:
        print(handle(json.loads(sys.stdin.read())))


if __name__ == "__main__":
    main()
