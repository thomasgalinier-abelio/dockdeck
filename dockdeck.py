#!/usr/bin/env python3
"""Dockdeck — gestionnaire Docker natif GNOME (GTK4 + libadwaita). Zéro dépendance : parle
directement au socket Docker, rafraîchi en temps réel par le flux /events (pas de polling)."""
import functools, gi, glob, json, os, re, socket, threading, time, shutil, subprocess, http.client
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from urllib.parse import quote

gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1')
from gi.repository import Gtk, Adw, GLib, Gio, Gdk, GObject  # noqa: E402

__version__ = '1.0.1'
APP_ID = 'org.dockdeck.Dockdeck'
CONF = os.path.join(GLib.get_user_config_dir(), 'dockdeck.ini')
# ponytail: socket unix uniquement (DOCKER_HOST tcp:// non géré)
SOCK = os.environ.get('DOCKER_HOST', 'unix:///var/run/docker.sock').removeprefix('unix://')
P, S = 'com.docker.compose.project', 'com.docker.compose.service'
WD, CF = 'com.docker.compose.project.working_dir', 'com.docker.compose.project.config_files'
ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07')
MAX_LINES = 10000
LOG_ERR = re.compile(r'\b(errors?|err|fatal|panic|exception|critical|crit|emerg|traceback)\b|level=(error|fatal)'
                     r'|\bfail(ed|ure)?\b', re.I)
LOG_WARN = re.compile(r'\b(warn|warning)\b|level=warn', re.I)
EVENTS = ['create', 'start', 'stop', 'die', 'kill', 'oom', 'destroy', 'pause', 'unpause', 'rename', 'health_status',
          'delete', 'tag', 'untag', 'pull', 'import', 'load', 'connect', 'disconnect']
SECTIONS = [('containers', 'Conteneurs', 'package-x-generic-symbolic'),
            ('stats', 'Ressources', 'power-profile-performance-symbolic'),
            ('images', 'Images', 'media-optical-symbolic'),
            ('volumes', 'Volumes', 'drive-harddisk-symbolic'),
            ('networks', 'Réseaux', 'network-wired-symbolic'),
            ('system', 'Système', 'computer-symbolic')]

CSS = """
.dot { min-width: 10px; min-height: 10px; border-radius: 99px; margin: 0 4px;
       background: alpha(currentColor, .25); }
.dot.running { background: var(--success-color); box-shadow: 0 0 6px alpha(var(--success-color), .6); }
.dot.paused, .dot.restarting, .dot.starting, .dot.created { background: var(--warning-color); }
.dot.dead, .dot.unhealthy { background: var(--error-color); }
.port { padding: 0 9px; min-height: 24px; border-radius: 99px; font-size: .85em; font-weight: 600;
        color: var(--accent-color); background: alpha(var(--accent-bg-color), .14); }
.port:hover { background: alpha(var(--accent-bg-color), .26); }
.logs { background: var(--view-bg-color); font-size: 10pt; }
.big { font-size: 2.2em; font-weight: 800; }
"""


# ── Docker API ──────────────────────────────────────────────────────────────────────────────
class DockerError(Exception):
    pass


class _Conn(http.client.HTTPConnection):
    def __init__(self, timeout):
        super().__init__('docker', timeout=timeout)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(SOCK)


def _open(method, path, timeout=60):
    c = _Conn(timeout)
    c.request(method, path)
    r = c.getresponse()
    if r.status >= 400:
        raw = r.read(); c.close()
        try: msg = json.loads(raw)['message']
        except Exception: msg = raw.decode(errors='replace').strip() or r.reason
        raise DockerError(msg)
    return c, r


def api(method, path, timeout=60):
    c, r = _open(method, path, timeout)
    data = r.read(); c.close()
    return json.loads(data) if data.strip() else None


def get(path):
    return api('GET', path)


def filters(**f):
    return 'filters=' + quote(json.dumps(f))


# ── Helpers ─────────────────────────────────────────────────────────────────────────────────
def ui(fn, *a):
    GLib.idle_add(lambda: fn(*a) and False)


def hsize(n):
    for u in ('o', 'ko', 'Mo', 'Go'):
        if abs(n) < 1000: return f'{n:.0f} {u}' if u in ('o', 'ko') else f'{n:.1f} {u}'.replace('.', ',')
        n /= 1000
    return f'{n:.2f} To'.replace('.', ',')


def ago(ts):
    d = time.time() - ts
    for s, u in ((31536000, 'an'), (2592000, 'mois'), (86400, 'j'), (3600, 'h'), (60, 'min')):
        if d >= s:
            n = int(d // s)
            return f'il y a {n} {u}' + ('s' if u == 'an' and n > 1 else '')
    return "à l'instant"


def iso(s):
    if not s or s.startswith('0001'): return None
    return datetime.fromisoformat(s[:19] + '+00:00').timestamp()


def fmt_date(s):
    t = iso(s)
    return f"{datetime.fromtimestamp(t):%d/%m/%Y %H:%M} ({ago(t)})" if t else '—'


def tilde(p):
    return p.replace(os.path.expanduser('~'), '~', 1) if p else ''


def labels(c):
    return c.get('Labels') or {}


def cname(c):
    return c['Names'][0].lstrip('/')


def cstate(c):
    s, st = c['State'], c.get('Status', '')
    if s == 'running' and '(unhealthy)' in st: return 'unhealthy'
    if s == 'running' and 'health: starting' in st: return 'starting'
    return s


@functools.cache
def _adw_icon(name):
    f = glob.glob(f'/usr/share/icons/Adwaita/symbolic/*/{name}.svg')
    return Gio.FileIcon.new(Gio.File.new_for_path(f[0])) if f else None


def pct(v):
    return f'{v:.1f} %'.replace('.', ',')


def parse_stats(s, prev=None):
    """Échantillon /stats → dict (cpu %, mémoire, débits réseau o/s) ; None si le conteneur est arrêté."""
    cpu, pre = s.get('cpu_stats') or {}, s.get('precpu_stats') or {}
    if not cpu.get('system_cpu_usage'): return None
    ncpu = cpu.get('online_cpus') or 1
    cd = cpu['cpu_usage']['total_usage'] - (pre.get('cpu_usage') or {}).get('total_usage', 0)
    sd = cpu['system_cpu_usage'] - pre.get('system_cpu_usage', 0)
    m = s.get('memory_stats') or {}
    nets = (s.get('networks') or {}).values()
    d = dict(cpu=cd / sd * ncpu * 100 if sd > 0 and cd >= 0 else 0, ncpu=ncpu,
             mem=m.get('usage', 0) - (m.get('stats') or {}).get('inactive_file', 0), lim=m.get('limit') or 1,
             rx=sum(n['rx_bytes'] for n in nets), tx=sum(n['tx_bytes'] for n in nets), t=time.monotonic(),
             rrx=0, rtx=0, net=0, rated=bool(prev))
    if prev:
        dt = max(d['t'] - prev['t'], 0.1)
        d['rrx'], d['rtx'] = max(d['rx'] - prev['rx'], 0) / dt, max(d['tx'] - prev['tx'], 0) / dt
        d['net'] = d['rrx'] + d['rtx']
    return d


# Compat libadwaita 1.5 / GTK 4.14 (Ubuntu 24.04) : Spinner et ToggleGroup n'existent qu'à partir d'Adw 1.6 / 1.7
Spinner = getattr(Adw, 'Spinner', None) or (lambda **kw: Gtk.Spinner(spinning=True, **kw))


def toggle_group(items, active, cb):
    """Adw.ToggleGroup si dispo, sinon boutons liés ; get_active_name() dans les deux cas."""
    if hasattr(Adw, 'ToggleGroup'):
        tg = Adw.ToggleGroup(valign=Gtk.Align.CENTER)
        for name, label in items: tg.add(Adw.Toggle(name=name, label=label))
        tg.set_active_name(active)
        tg.connect('notify::active-name', lambda *_: cb())
        return tg
    box, btns = Gtk.Box(css_classes=['linked'], valign=Gtk.Align.CENTER), {}
    for name, label in items:
        b = btns[name] = Gtk.ToggleButton(label=label, active=name == active, group=next(iter(btns.values()), None))
        b.connect('toggled', lambda b: b.get_active() and cb())
        box.append(b)
    box.get_active_name = lambda: next(n for n, b in btns.items() if b.get_active())
    return box


def sym(name):
    """Icône Adwaita quel que soit le thème (Breeze & co n'ont pas toutes les symboliques)."""
    g = _adw_icon(name)
    return Gtk.Image(gicon=g) if g else Gtk.Image(icon_name=name)


def dot(state):
    return Gtk.Box(css_classes=['dot', state or 'none'], valign=Gtk.Align.CENTER, tooltip_text=state)


def btn(icon, tip, action=None, target=None, cb=None, classes=('flat',)):
    b = Gtk.Button(child=sym(icon), tooltip_text=tip, valign=Gtk.Align.CENTER, css_classes=list(classes))
    if action: b.set_action_name(action); b.set_action_target_value(GLib.Variant('s', target))
    if cb: b.connect('clicked', lambda *_: cb())
    return b


def menu_btn(items, target):
    m = Gio.Menu()
    for label, action in items:
        m.append_item(Gio.MenuItem.new(label, f'{action}::{target}'))
    return Gtk.MenuButton(icon_name='view-more-symbolic', menu_model=m, valign=Gtk.Align.CENTER,
                          css_classes=['flat'], tooltip_text="Plus d'actions")


def hbox(*children, spacing=4):
    b = Gtk.Box(spacing=spacing, valign=Gtk.Align.CENTER)
    for c in children: b.append(c)
    return b


def row(title, subtitle='', prop=False, **kw):
    if not prop: kw.setdefault('title_lines', 1); kw.setdefault('subtitle_lines', 2)
    return Adw.ActionRow(title=title, subtitle=subtitle, use_markup=False, subtitle_selectable=prop,
                         css_classes=['property'] if prop else [], **kw)


def clear(box):
    while (c := box.get_first_child()): box.remove(c)


def open_uri(win, uri):
    Gtk.UriLauncher(uri=uri).launch(win, None, None, None)


def open_dir(win, path):
    Gtk.FileLauncher(file=Gio.File.new_for_path(path)).launch(win, None, None, None)


# ── Fenêtre principale ──────────────────────────────────────────────────────────────────────
class Win(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title='Dockdeck', default_width=1180, default_height=760,
                         width_request=360, height_request=400)
        self.data = dict(containers=[], images=[], volumes=[], networks=[], version=None)
        self.df = None; self.df_loading = False
        self.busy = set(); self.query = ''; self.section = 'containers'
        self.refreshing = self.dirty = False; self.refresh_src = 0; self.detail = None
        self.killed, self.alerted = {}, {}
        self.res_rows, self.res_data, self.res_conns, self.res_timer, self.res_box = {}, {}, {}, 0, None

        # Sidebar
        self.side = Gtk.ListBox(css_classes=['navigation-sidebar'])
        self.counts = {}
        for key, title, icon in SECTIONS:
            r = Gtk.ListBoxRow(); r.key = key
            self.counts[key] = Gtk.Label(css_classes=['dim-label', 'numeric'])
            r.set_child(hbox(sym(icon), Gtk.Label(label=title, xalign=0, hexpand=True),
                             self.counts[key], spacing=12))
            self.side.append(r)
        self.side.connect('row-activated', lambda _l, r: self.show(r.key, reveal=True))
        self.engine = Gtk.Label(css_classes=['dim-label', 'caption'], margin_top=8, margin_bottom=8)
        sidetv = Adw.ToolbarView(content=Gtk.ScrolledWindow(child=self.side, vexpand=True))
        sidetv.add_top_bar(Adw.HeaderBar(title_widget=Adw.WindowTitle(title='Dockdeck')))
        sidetv.add_bottom_bar(self.engine)

        # Contenu
        self.wtitle = Adw.WindowTitle()
        hb = Adw.HeaderBar(title_widget=self.wtitle)
        self.search_btn = Gtk.ToggleButton(icon_name='system-search-symbolic', tooltip_text='Filtrer (Ctrl+F)')
        hb.pack_end(self.search_btn)
        hb.pack_end(btn('view-refresh-symbolic', 'Actualiser (Ctrl+R)', 'win.refresh', ''))
        self.conf = GLib.KeyFile()
        try: self.conf.load_from_file(CONF, GLib.KeyFileFlags.NONE)
        except GLib.Error: pass
        self.hide_btn = Gtk.ToggleButton(child=sym('view-conceal-symbolic'), active=self.pref('hide_stopped'),
                                         tooltip_text='Masquer les conteneurs arrêtés (Ctrl+H)')
        self.hide_btn.connect('toggled', lambda b: (self.set_pref('hide_stopped', b.get_active()), self.render()))
        hb.pack_end(self.hide_btn)
        self.add_btn = btn('list-add-symbolic', 'Lancer un projet compose…', cb=self.launch_project)
        hb.pack_start(self.add_btn)
        self.entry = Gtk.SearchEntry(placeholder_text='Filtrer par nom, image, projet…', hexpand=True)
        self.entry.connect('search-changed', self.on_search)
        self.sbar = Gtk.SearchBar(child=Adw.Clamp(child=self.entry, maximum_size=520))
        self.sbar.connect_entry(self.entry)
        self.sbar.set_key_capture_widget(self)
        self.search_btn.bind_property('active', self.sbar, 'search-mode-enabled',
                                      GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE)
        self.banner = Adw.Banner(button_label='Réessayer')
        self.banner.connect('button-clicked', lambda *_: self.refresh())
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE, transition_duration=120)
        self.pages = {}
        for key, *_ in SECTIONS:
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24,
                          margin_top=24, margin_bottom=32, margin_start=12, margin_end=12)
            self.stack.add_named(Gtk.ScrolledWindow(
                child=Adw.Clamp(child=box, maximum_size=1040, tightening_threshold=760),
                hscrollbar_policy=Gtk.PolicyType.NEVER), key)
            self.pages[key] = box
        main = Adw.ToolbarView(content=self.stack)
        for bar in (hb, self.sbar, self.banner): main.add_top_bar(bar)
        self.nav = Adw.NavigationView()
        self.nav.add(Adw.NavigationPage(child=main, title='Docker', tag='main'))
        self.nav.connect('popped', self.on_popped)

        self.split = Adw.NavigationSplitView(
            sidebar=Adw.NavigationPage(child=sidetv, title='Dockdeck'),
            content=Adw.NavigationPage(child=self.nav, title='Docker'), min_sidebar_width=200)
        self.toasts = Adw.ToastOverlay(child=self.split)
        self.set_content(self.toasts)
        bp = Adw.Breakpoint.new(Adw.BreakpointCondition.parse('max-width: 680sp'))
        bp.add_setter(self.split, 'collapsed', True)
        self.add_breakpoint(bp)

        # Actions
        acts = {
            'refresh': lambda _: self.refresh(force_df=True),
            'search': lambda _: self.detail.toggle_search() if self.detail else
                                self.search_btn.set_active(not self.search_btn.get_active()),
            'section': lambda k: self.show(k),
            'hide-stopped': lambda _: self.hide_btn.set_active(not self.hide_btn.get_active()),
            'ctr-start': lambda i: self.ctr_op(i, 'start', 'démarré'),
            'ctr-stop': lambda i: self.ctr_op(i, 'stop', 'arrêté'),
            'ctr-restart': lambda i: self.ctr_op(i, 'restart', 'redémarré'),
            'ctr-rm': self.ctr_rm, 'ctr-shell': self.shell, 'ctr-open': self.open_detail,
            'proj-start': lambda p: self.compose(p, 'démarré', 'start'),
            'proj-stop': lambda p: self.compose(p, 'arrêté', 'stop'),
            'proj-restart': lambda p: self.compose(p, 'redémarré', 'restart'),
            'proj-up': lambda p: self.compose(p, 'recréé', 'up', '-d', '--remove-orphans'),
            'proj-pull': lambda p: self.compose(p, 'mis à jour', ['pull', '--ignore-buildable', '--ignore-pull-failures'],
                                                ['up', '-d', '--remove-orphans'], start_msg='Téléchargement des images…'),
            'proj-file': self.proj_file, 'proj-forget': self.proj_forget,
            'proj-down': self.proj_down, 'proj-dir': self.proj_dir,
            'proj-logs': lambda p: self.push_page(ProjectLogs(self, p)),
            'img-rm': self.img_rm, 'vol-rm': self.vol_rm, 'net-rm': self.net_rm,
        }
        for name, fn in acts.items():
            a = Gio.SimpleAction(name=name, parameter_type=GLib.VariantType('s'))
            a.connect('activate', lambda _a, v, fn=fn: fn(v.get_string()))
            self.add_action(a)
        app.set_accels_for_action("win.refresh('')", ['<Ctrl>r', 'F5'])
        app.set_accels_for_action("win.search('')", ['<Ctrl>f'])
        app.set_accels_for_action("win.hide-stopped('')", ['<Ctrl>h'])
        for i, (key, *_) in enumerate(SECTIONS, 1):
            app.set_accels_for_action(f"win.section('{key}')", [f'<Ctrl>{i}', f'<Alt>{i}'])

        self.side.select_row(self.side.get_row_at_index(0))
        self.show('containers')
        threading.Thread(target=self.watch, daemon=True).start()

    # ── Infra ──
    def pref(self, key):
        try: return self.conf.get_boolean('ui', key)
        except GLib.Error: return False

    def set_pref(self, key, val):
        self.conf.set_boolean('ui', key, val)
        self.save_conf()

    def save_conf(self):
        try: os.makedirs(os.path.dirname(CONF), exist_ok=True); self.conf.save_to_file(CONF)
        except GLib.Error as e: self.fail(e)

    def run(self, fn, ok=None, err=None, always=None):
        def work():
            try: r = fn()
            except Exception as e:
                ui(err or self.fail, e)
            else:
                if ok: ui(ok, r)
            if always: ui(always)
        threading.Thread(target=work, daemon=True).start()

    def fail(self, e):
        self.toast(str(e) or e.__class__.__name__, 5)

    def toast(self, msg, timeout=3):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(msg), timeout=timeout))

    def confirm(self, heading, body, label, fn):
        d = Adw.AlertDialog(heading=heading, body=body)
        d.add_response('cancel', 'Annuler'); d.add_response('ok', label)
        d.set_response_appearance('ok', Adw.ResponseAppearance.DESTRUCTIVE)
        d.set_default_response('cancel'); d.set_close_response('cancel')
        d.connect('response', lambda _d, r: r == 'ok' and fn())
        d.present(self)

    def watch(self):
        f = filters(type=['container', 'image', 'volume', 'network'], event=EVENTS)
        while True:
            try:
                c, r = _open('GET', f'/events?{f}', timeout=None)
                ui(self.refresh)
                while (line := r.readline()): ui(self.on_event, json.loads(line))
                e = 'flux d\'événements interrompu'
            except Exception as ex:
                e = ex
            ui(self.offline, e)
            time.sleep(3)

    def on_event(self, ev):
        self.soon()
        if ev.get('Type') != 'container': return
        a, actor = ev.get('Action', ''), ev.get('Actor') or {}
        cid, attrs = actor.get('ID', ''), actor.get('Attributes') or {}
        name, now = attrs.get('name', cid[:12]), time.time()
        if a == 'kill':  # arrêt volontaire (docker stop, compose down, Dockdeck…) : pas d'alerte
            self.killed[cid] = now
        elif a == 'die' and attrs.get('exitCode', '0') != '0' and now - self.killed.pop(cid, 0) > 30:
            self.alert(cid, 'die', f"{name} s'est arrêté", f"Code de sortie {attrs.get('exitCode')}")
        elif a == 'oom':
            self.alert(cid, 'oom', f'{name} manque de mémoire', 'Le noyau a tué un processus (OOM)')
        elif a.startswith('health_status') and a.endswith('unhealthy'):
            self.alert(cid, 'health', f'{name} est en mauvaise santé', 'Le healthcheck échoue')

    def alert(self, cid, kind, title, body):
        now = time.time()
        if now - self.alerted.get((cid, kind), 0) < 120: return  # anti-spam (boucle de redémarrage)
        self.alerted[(cid, kind)] = now
        if self.is_active():
            self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(title), timeout=8, button_label='Voir',
                                            action_name='win.ctr-open', action_target=GLib.Variant('s', cid)))
            return
        n = Gio.Notification.new(title)
        n.set_body(body + ' — cliquer pour voir les journaux')
        n.set_priority(Gio.NotificationPriority.HIGH)
        n.set_default_action(f'app.open-ctr::{cid}')
        self.get_application().send_notification(f'{kind}-{cid}', n)

    def offline(self, e):
        self.banner.set_title(GLib.markup_escape_text(f'Docker est injoignable — {e}'))
        self.banner.set_revealed(True)

    def soon(self):
        if self.refresh_src: GLib.source_remove(self.refresh_src)
        self.refresh_src = GLib.timeout_add(250, self._soon)

    def _soon(self):
        self.refresh_src = 0; self.refresh()

    def refresh(self, force_df=False):
        if force_df: self.df = None
        if self.refreshing: self.dirty = True; return
        self.refreshing = True
        need_version = not self.data['version']

        def work():
            with ThreadPoolExecutor(5) as ex:
                f = {k: ex.submit(get, p) for k, p in [('containers', '/containers/json?all=1'),
                     ('images', '/images/json'), ('volumes', '/volumes'), ('networks', '/networks')]
                     + ([('version', '/version')] if need_version else [])}
                d = {k: v.result() for k, v in f.items()}
            d['volumes'] = d['volumes'].get('Volumes') or []
            return d

        def done():
            self.refreshing = False
            if self.dirty: self.dirty = False; self.refresh()
        self.run(work, self.loaded, self.offline, done)

    def loaded(self, d):
        self.banner.set_revealed(False)
        self.data.update(d)
        cs = d['containers']; run = sum(c['State'] == 'running' for c in cs)
        self.counts['containers'].set_label(f'{run}/{len(cs)}')
        for k in ('images', 'volumes', 'networks'): self.counts[k].set_label(str(len(d[k])))
        v = self.data['version']
        if v: self.engine.set_label(f"Docker {v['Version']} · API {v['ApiVersion']}")
        known, seen = self.known(), {}
        for c in cs:
            L = labels(c)
            if L.get(P) and L.get(CF): seen[L[P]] = {'wd': L.get(WD), 'files': L[CF].split(',')}
        if any(known.get(p) != v for p, v in seen.items()): self.remember(known | seen)
        self.render()
        if self.detail: self.detail.update()
        if self.section in ('volumes', 'system'): self.load_df()

    def load_df(self):
        # ponytail: /system/df est lent (calcul des tailles de volumes) → chargé à la demande, en
        # parallèle par type, et mis en cache jusqu'au prochain Ctrl+R / nettoyage.
        if self.df is not None or self.df_loading: return
        self.df_loading = True

        def work():
            with ThreadPoolExecutor(4) as ex:
                parts = ex.map(lambda t: get(f'/system/df?type={t}'),
                               ['volume', 'image', 'container', 'build-cache'])
                d = {}
                for p in parts: d.update({k: v for k, v in p.items() if v})
            return d

        def ok(d): self.df = d; self.render()

        def always(): self.df_loading = False
        self.run(work, ok, always=always)

    # ── Navigation ──
    def show(self, key, reveal=False):
        self.section = key
        self.stack.set_visible_child_name(key)
        r = self.side.get_row_at_index([s[0] for s in SECTIONS].index(key))
        if self.side.get_selected_row() is not r: self.side.select_row(r)
        if self.nav.get_visible_page() is not self.nav.find_page('main'): self.nav.pop_to_tag('main')
        if reveal or self.split.get_collapsed(): self.split.set_show_content(True)
        self.hide_btn.set_visible(key == 'containers'); self.add_btn.set_visible(key == 'containers')
        if key != 'stats': self.res_stop()
        self.render()
        if key in ('volumes', 'system'): self.load_df()

    def on_search(self, e):
        self.query = e.get_text().strip().lower(); self.render()

    def match(self, *fields):
        return not self.query or any(self.query in (f or '').lower() for f in fields)

    def render(self):
        box = self.pages[self.section]
        clear(box)
        if not self.data['version']:
            return box.append(Spinner(width_request=32, height_request=32, vexpand=True, valign=Gtk.Align.CENTER))
        getattr(self, 'render_' + self.section)(box)

    def empty(self, box, icon, title, desc=''):
        if self.query: icon, title, desc = 'system-search-symbolic', 'Aucun résultat', f'Rien ne correspond à « {self.query} »'
        box.append(Adw.StatusPage(icon_name=icon, title=title, description=desc, vexpand=True))

    def find(self, cid):
        return next((c for c in self.data['containers'] if c['Id'] == cid), None)

    # ── Conteneurs ──
    def render_containers(self, box):
        cs = self.data['containers']; run = sum(c['State'] == 'running' for c in cs)
        hide = self.hide_btn.get_active()
        self.wtitle.set_title('Conteneurs')
        self.wtitle.set_subtitle(f'{run} en cours sur {len(cs)}' + (f' · {len(cs) - run} masqué' + ('s' if len(cs) - run > 1 else '') if hide and run < len(cs) else ''))
        projects = {}
        for c in cs: projects.setdefault(labels(c).get(P), []).append(c)
        shown = 0
        for proj in sorted(projects, key=lambda p: (p is None, p or '')):
            allc = sorted(projects[proj], key=cname)
            vis = [c for c in allc if self.match(cname(c), c['Image'], proj, labels(c).get(S))
                   and not (hide and c['State'] in ('exited', 'created', 'dead'))]
            if not vis: continue
            shown += 1
            g = Adw.PreferencesGroup(title=proj or 'Conteneurs isolés')
            if proj:
                n = sum(c['State'] == 'running' for c in allc)
                g.set_description(f"{n}/{len(allc)} en cours · {tilde(labels(allc[0]).get(WD, ''))}")
                g.set_header_suffix(self.proj_actions(proj, n, len(allc)))
            for c in vis: g.add(self.ctr_row(c, proj))
            box.append(g)
        known = self.known()
        stopped = [p for p in sorted(known) if p not in projects and not hide and self.match(p, known[p].get('wd'))]
        if stopped:
            shown += 1
            g = Adw.PreferencesGroup(title='Projets arrêtés',
                                     description='Projets compose déjà vus, sans conteneur actuellement')
            for p in stopped:
                r = row(p, tilde(known[p].get('wd')))
                r.add_prefix(dot(None))
                if 'proj:' + p in self.busy: r.add_suffix(Spinner())
                else:
                    r.add_suffix(btn('media-playback-start-symbolic', 'Lancer (up -d)', 'win.proj-up', p))
                    r.add_suffix(menu_btn([('Ouvrir le fichier compose', 'win.proj-file'),
                                           ('Ouvrir le dossier', 'win.proj-dir'),
                                           ('Oublier ce projet', 'win.proj-forget')], p))
                g.add(r)
            box.append(g)
        if not shown and hide and cs and not self.query:
            self.empty(box, 'view-conceal-symbolic', 'Aucun conteneur en cours',
                       f'{len(cs) - run} conteneurs arrêtés sont masqués (Ctrl+H pour les afficher).')
        elif not shown:
            self.empty(box, 'package-x-generic-symbolic', 'Aucun conteneur',
                       'Lance un « docker run » ou « docker compose up » : il apparaîtra ici en direct.')

    def proj_actions(self, proj, run, total):
        b = hbox()
        if 'proj:' + proj in self.busy or self.busy & {c['Id'] for c in self.proj_ctrs(proj)}:
            b.append(Spinner()); return b
        if run < total: b.append(btn('media-playback-start-symbolic', 'Démarrer le projet', 'win.proj-start', proj))
        if run:
            b.append(btn('media-playback-stop-symbolic', 'Arrêter le projet', 'win.proj-stop', proj))
            b.append(btn('view-refresh-symbolic', 'Redémarrer le projet', 'win.proj-restart', proj))
        b.append(btn('format-justify-left-symbolic', 'Journaux du projet', 'win.proj-logs', proj))
        b.append(menu_btn([('Mettre à jour (pull + up -d)', 'win.proj-pull'), ('Recréer (up -d)', 'win.proj-up'),
                           ('Ouvrir le fichier compose', 'win.proj-file'), ('Ouvrir le dossier', 'win.proj-dir'),
                           ('Supprimer (down)…', 'win.proj-down')], proj))
        return b

    def ctr_row(self, c, proj):
        name = cname(c)
        title = name.removeprefix(proj + '-') if proj else name
        image = c['Image'][7:19] if c['Image'].startswith('sha256:') else c['Image'].split('@')[0]
        r = row(title, f"{image} · {c['Status']}", activatable=True, tooltip_text=name)
        r.add_prefix(dot(cstate(c)))
        seen = set()
        for p in c.get('Ports', []):
            pub = p.get('PublicPort')
            if not pub or pub in seen or len(seen) == 3: continue
            seen.add(pub)
            pb = Gtk.Button(label=f":{pub}", css_classes=['port'], valign=Gtk.Align.CENTER,
                            tooltip_text=f"Ouvrir http://localhost:{pub} → {p['PrivatePort']}/{p['Type']}")
            pb.connect('clicked', lambda _b, pub=pub: open_uri(self, f'http://localhost:{pub}'))
            r.add_suffix(pb)
        r.add_suffix(self.ctr_buttons(c))
        r.connect('activated', lambda *_: self.open_detail(c['Id']))
        return r

    def ctr_buttons(self, c, menu=True):
        cid = c['Id']; b = hbox()
        if cid in self.busy:
            b.append(Spinner()); return b
        if c['State'] in ('running', 'restarting'):
            b.append(btn('media-playback-stop-symbolic', 'Arrêter', 'win.ctr-stop', cid))
            b.append(btn('view-refresh-symbolic', 'Redémarrer', 'win.ctr-restart', cid))
        else:
            b.append(btn('media-playback-start-symbolic', 'Démarrer', 'win.ctr-start', cid))
        if menu:
            items = [('Journaux et détails', 'win.ctr-open')]
            if c['State'] == 'running': items.append(('Ouvrir un terminal', 'win.ctr-shell'))
            b.append(menu_btn(items + [('Supprimer…', 'win.ctr-rm')], cid))
        return b

    def ctr_op(self, cid, op, label):
        c = self.find(cid); name = cname(c) if c else cid[:12]
        self.busy.add(cid); self.render()
        if self.detail: self.detail.update()

        def always():
            self.busy.discard(cid); self.refresh()
        self.run(lambda: api('POST', f'/containers/{cid}/{op}', timeout=180),
                 lambda _: self.toast(f'{name} {label}'), always=always)

    def ctr_rm(self, cid):
        c = self.find(cid); name = cname(c) if c else cid[:12]
        self.confirm(f'Supprimer {name} ?', 'Le conteneur sera arrêté puis supprimé. Ses volumes sont conservés.',
                     'Supprimer', lambda: self.run(lambda: api('DELETE', f'/containers/{cid}?force=1'),
                                                    lambda _: self.toast(f'{name} supprimé')))

    def shell(self, cid):
        cmd = ['docker', 'exec', '-it', cid, 'sh', '-c', 'command -v bash >/dev/null && exec bash || exec sh']
        term = ['xdg-terminal-exec'] if shutil.which('xdg-terminal-exec') else ['gnome-terminal', '--']
        try: subprocess.Popen(term + cmd, start_new_session=True)
        except OSError as e: self.fail(e)

    def open_detail(self, cid):
        self.push_page(Detail(self, cid))

    def push_page(self, page):
        if self.detail: self.nav.pop_to_tag('main')
        self.detail = page  # page poussée courante (Detail ou ProjectLogs)
        self.sbar.set_key_capture_widget(None)
        self.nav.push(page)

    def on_popped(self, _nav, page):
        if page is self.detail:
            page.close(); self.detail = None
            self.sbar.set_key_capture_widget(self)

    # ── Compose ──
    def proj_ctrs(self, proj):
        return [c for c in self.data['containers'] if labels(c).get(P) == proj]

    def known(self):
        """Projets compose déjà vus {nom: {wd, files}} — pour pouvoir relancer un projet après un down."""
        try: return json.loads(self.conf.get_string('ui', 'projects'))
        except (GLib.Error, ValueError): return {}

    def remember(self, known):
        self.conf.set_string('ui', 'projects', json.dumps(known, sort_keys=True))
        self.save_conf()

    def proj_src(self, proj):
        """(dossier, fichiers compose existants) : depuis les conteneurs du projet, sinon depuis la mémoire."""
        cs = self.proj_ctrs(proj)
        if cs: wd, files = labels(cs[0]).get(WD), (labels(cs[0]).get(CF) or '').split(',')
        else: k = self.known().get(proj) or {}; wd, files = k.get('wd'), k.get('files') or []
        return wd, [f for f in files if f and os.path.exists(f)]

    def compose(self, proj, label, *args, start_msg=None, src=None):
        """docker compose sur un projet ; args = une commande, ou plusieurs listes enchaînées.
        proj=None + src=(dossier, [fichier]) pour lancer un nouveau projet."""
        wd, files = src or self.proj_src(proj)
        name = proj or os.path.basename(wd or '') or 'projet'
        base = ['docker', 'compose', *(['-p', proj] if proj else []), *sum((['-f', f] for f in files), [])]
        steps = [base + a for a in args] if isinstance(args[0], list) else [base + list(args)]
        ids = {c['Id'] for c in self.proj_ctrs(proj)} | {'proj:' + name}
        self.busy |= ids; self.render()
        if start_msg: self.toast(f"{name} : {start_msg}")

        def work():
            for cmd in steps:
                r = subprocess.run(cmd, cwd=wd if wd and os.path.isdir(wd) else None,
                                   capture_output=True, text=True, timeout=1800)
                if r.returncode:
                    lines = [l for l in r.stderr.strip().splitlines() if l.strip()]
                    raise DockerError(f'{name} : ' + (lines[-1] if lines else 'échec de docker compose'))

        def always():
            self.busy -= ids; self.refresh()
        self.run(work, lambda _: self.toast(f'Projet {name} {label}'), always=always)

    def launch_project(self):
        f = Gtk.FileFilter(name='Fichiers compose (*.yml, *.yaml)')
        for pat in ('*.yml', '*.yaml'): f.add_pattern(pat)
        store = Gio.ListStore.new(Gtk.FileFilter); store.append(f)
        d = Gtk.FileDialog(title='Choisir un fichier compose à lancer', filters=store,
                           initial_folder=Gio.File.new_for_path(os.path.expanduser('~')))

        def done(d, res):
            try: path = d.open_finish(res).get_path()
            except GLib.Error: return  # annulé
            self.compose(None, 'lancé', 'up', '-d', src=(os.path.dirname(path), [path]), start_msg='lancement…')
        d.open(self, None, done)

    def proj_forget(self, proj):
        k = self.known(); k.pop(proj, None); self.remember(k); self.render()

    def proj_down(self, proj):
        self.confirm(f'Supprimer le projet {proj} ?',
                     'docker compose down : les conteneurs et réseaux du projet seront supprimés. '
                     'Les volumes et les images sont conservés.',
                     'Supprimer', lambda: self.compose(proj, 'supprimé', 'down'))

    def proj_file(self, proj):
        files = self.proj_src(proj)[1]
        if files: Gtk.FileLauncher(file=Gio.File.new_for_path(files[0])).launch(self, None, None, None)
        else: self.toast('Fichier compose introuvable')

    def proj_dir(self, proj):
        wd = self.proj_src(proj)[0]
        if wd and os.path.isdir(wd): open_dir(self, wd)
        else: self.toast('Dossier du projet introuvable')

    # ── Ressources (docker stats) ──
    FLOORS = {'cpu': 5, 'mem': 50e6, 'net': 10e3}

    def render_stats(self, box):
        if not self.res_box:
            self.res_sort = tg = toggle_group((('cpu', 'Processeur'), ('mem', 'Mémoire'), ('net', 'Réseau')),
                                              'cpu', self.res_draw)
            self.res_total = Gtk.Label(xalign=0, hexpand=True, wrap=True, css_classes=['dim-label'])
            self.res_list = Gtk.ListBox(css_classes=['boxed-list'], selection_mode=Gtk.SelectionMode.NONE)
            self.res_list.set_sort_func(lambda a, b: (self.res_val(b) > self.res_val(a)) - (self.res_val(b) < self.res_val(a)))
            self.res_list.set_placeholder(Gtk.Label(label='Aucun conteneur en cours', css_classes=['dim-label'],
                                                    margin_top=24, margin_bottom=24))
            self.res_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            self.res_box.append(hbox(self.res_total, tg, spacing=12)); self.res_box.append(self.res_list)
        self.wtitle.set_title('Ressources'); self.wtitle.set_subtitle('Conteneurs en cours, en direct')
        box.append(self.res_box)
        run = {c['Id']: c for c in self.data['containers']
               if c['State'] == 'running' and self.match(cname(c), c['Image'], labels(c).get(P))}
        for cid in [i for i in self.res_rows if i not in run]:
            self.res_list.remove(self.res_rows.pop(cid)); self.res_stop(cid)
        for cid, c in run.items():
            if cid not in self.res_rows:
                r = row(cname(c), '…', activatable=True)
                r.cid, r.hist = cid, {k: deque(maxlen=60) for k in self.FLOORS}
                r.spark = Spark(5); r.add_prefix(dot(cstate(c))); r.add_suffix(r.spark)
                r.connect('activated', lambda _r, i=cid: self.open_detail(i))
                self.res_rows[cid] = r; self.res_list.append(r)
            if cid not in self.res_conns: self.res_stream(cid)
        if not self.res_timer: self.res_timer = GLib.timeout_add(1000, self.res_tick)

    def res_val(self, r):
        return (self.res_data.get(r.cid) or {}).get(self.res_sort.get_active_name(), 0)

    def res_stream(self, cid):
        st = self.res_conns[cid] = {'c': None}  # jeton propre à ce flux

        def work():
            prev = None
            try:
                st['c'], r = _open('GET', f'/containers/{cid}/stats?stream=1', timeout=None)
                while self.res_conns.get(cid) is st and (line := r.readline()):
                    prev = parse_stats(json.loads(line), prev)
                    if prev and prev['rated']: self.res_data[cid] = prev
            except Exception:
                pass
            ui(lambda: self.res_conns.get(cid) is st and self.res_conns.pop(cid) and None)
        threading.Thread(target=work, daemon=True).start()

    def res_stop(self, cid=None):
        for i in ([cid] if cid else list(self.res_conns)):
            st = self.res_conns.pop(i, None); self.res_data.pop(i, None)
            try: st['c'].sock.shutdown(socket.SHUT_RDWR)
            except Exception: pass
        if not cid:  # sortie de la vue : on repart de zéro à la prochaine visite
            for r in self.res_rows.values(): self.res_list.remove(r)
            self.res_rows.clear()
            if self.res_timer: GLib.source_remove(self.res_timer); self.res_timer = 0

    def res_tick(self):
        tc = tm = tn = 0
        for cid, r in self.res_rows.items():
            d = self.res_data.get(cid)
            if not d: continue
            tc, tm, tn = tc + d['cpu'], tm + d['mem'], tn + d['net']
            for k in self.FLOORS: r.hist[k].append(d[k])
            r.set_subtitle(f"{pct(d['cpu'])} · {hsize(d['mem'])} · ↓ {hsize(d['rrx'])}/s ↑ {hsize(d['rtx'])}/s")
        self.res_total.set_label(f'Total : {pct(tc)} de processeur · {hsize(tm)} de mémoire · {hsize(tn)}/s de réseau')
        self.res_draw()
        return True

    def res_draw(self):
        k = self.res_sort.get_active_name()
        for r in self.res_rows.values():
            r.spark.vals, r.spark.floor = r.hist[k], self.FLOORS[k]; r.spark.queue_draw()
        self.res_list.invalidate_sort()

    # ── Images ──
    def render_images(self, box):
        imgs = sorted(self.data['images'], key=lambda i: -i['Created'])
        used = Counter(c['ImageID'] for c in self.data['containers'])
        total = sum(i['Size'] for i in imgs)
        self.wtitle.set_title('Images'); self.wtitle.set_subtitle(f'{len(imgs)} images · {hsize(total)}')
        vis = [i for i in imgs if self.match(*(i.get('RepoTags') or []), i['Id'])]
        if not vis: return self.empty(box, 'media-optical-symbolic', 'Aucune image')
        g = Adw.PreferencesGroup(title='Images locales')
        dangling = sum(1 for i in imgs if not [t for t in i.get('RepoTags') or [] if t != '<none>:<none>'])
        if dangling:
            b = Gtk.Button(label=f'Nettoyer {dangling} orpheline' + ('s' if dangling > 1 else ''),
                           css_classes=['flat'], valign=Gtk.Align.CENTER,
                           tooltip_text='Supprimer les images sans tag (dangling)')
            b.connect('clicked', lambda *_: self.prune('images', 'Supprimer les images orphelines ?',
                                                       'Les images sans tag et inutilisées seront supprimées.'))
            g.set_header_suffix(b)
        for i in vis:
            tags = [t for t in i.get('RepoTags') or [] if t != '<none>:<none>']
            n = used.get(i['Id'], 0)
            r = row(tags[0] if tags else f"<sans tag> {i['Id'][7:19]}",
                    f"{hsize(i['Size'])} · {ago(i['Created'])} · "
                    + (f"{n} conteneur{'s' if n > 1 else ''}" if n else 'inutilisée'),
                    tooltip_text='\n'.join(tags) or i['Id'])
            r.add_prefix(dot('running' if n else None))
            r.add_suffix(btn('user-trash-symbolic', "Supprimer l'image", 'win.img-rm', i['Id']))
            g.add(r)
        box.append(g)

    def img_rm(self, iid):
        i = next((i for i in self.data['images'] if i['Id'] == iid), {})
        name = (i.get('RepoTags') or [iid[7:19]])[0]
        self.confirm(f'Supprimer {name} ?', "Il faudra la re-télécharger ou la reconstruire pour s'en resservir.",
                     'Supprimer', lambda: self.run(lambda: api('DELETE', f'/images/{iid}'),
                                                    lambda _: self.toast(f'{name} supprimée')))

    # ── Volumes ──
    def render_volumes(self, box):
        vols = self.data['volumes']
        sizes = {v['Name']: v.get('UsageData') or {} for v in (self.df or {}).get('Volumes') or []}
        users = {}
        for c in self.data['containers']:
            for m in c.get('Mounts', []):
                if m.get('Type') == 'volume': users.setdefault(m['Name'], []).append(cname(c))
        sub = f'{len(vols)} volumes'
        if self.df: sub += ' · ' + hsize(sum(max(s.get('Size', 0), 0) for s in sizes.values()))
        self.wtitle.set_title('Volumes'); self.wtitle.set_subtitle(sub)
        groups = {}
        for v in vols:
            L = v.get('Labels') or {}
            if self.match(v['Name'], L.get(P), *users.get(v['Name'], [])):
                groups.setdefault(L.get(P), []).append(v)
        if not groups: return self.empty(box, 'drive-harddisk-symbolic', 'Aucun volume')
        unused = [v['Name'] for v in vols if v['Name'] not in users]
        if not self.df:
            box.append(hbox(Spinner(), Gtk.Label(label='Calcul des tailles… (quelques secondes)',
                                                     css_classes=['dim-label']), spacing=12))
        elif unused:
            freed = sum(max(sizes.get(n, {}).get('Size', 0), 0) for n in unused)
            b = Gtk.Button(label='Nettoyer', css_classes=['pill', 'destructive-action'], valign=Gtk.Align.CENTER)
            b.connect('clicked', lambda *_: self.prune(
                'volumes', f'Supprimer {len(unused)} volumes inutilisés ?',
                f'{hsize(freed)} seront libérés. Les volumes non montés par un conteneur seront supprimés '
                'avec leurs données. Action irréversible.'))
            lab = Gtk.Label(label=f"{len(unused)} volume{'s' if len(unused) > 1 else ''} inutilisé"
                            f"{'s' if len(unused) > 1 else ''} · {hsize(freed)} récupérables",
                            css_classes=['dim-label'], xalign=0, hexpand=True)
            box.append(hbox(lab, b, spacing=12))
        for proj in sorted(groups, key=lambda p: (p is None, p or '')):
            g = Adw.PreferencesGroup(title=proj or 'Autres volumes')
            vs = sorted(groups[proj], key=lambda v: (-sizes.get(v['Name'], {}).get('Size', 0), v['Name']))
            for v in vs:
                name = v['Name']; L = v.get('Labels') or {}
                anon = re.fullmatch(r'[0-9a-f]{64}', name)
                title = L.get('com.docker.compose.volume') or ('Volume anonyme ' + name[:12] if anon else name)
                u = users.get(name, [])
                size = sizes.get(name, {}).get('Size')
                parts = [hsize(size) if size is not None and size >= 0 else '…',
                         ('utilisé par ' + ', '.join(u)) if u else 'inutilisé']
                if v.get('Driver') != 'local': parts.append(v['Driver'])
                r = row(title, ' · '.join(parts), tooltip_text=f"{name}\n{v.get('Mountpoint', '')}", activatable=True)
                r.connect('activated', lambda _r, n=name, t=title: self.push_page(VolumeBrowser(self, n, t)))
                r.add_suffix(btn('folder-open-symbolic', 'Explorer le contenu',
                                 cb=lambda n=name, t=title: self.push_page(VolumeBrowser(self, n, t))))
                r.add_prefix(dot('running' if u else None))
                d = btn('user-trash-symbolic', 'Supprimer le volume', 'win.vol-rm', name)
                if u: d.set_sensitive(False); d.set_tooltip_text('Utilisé par un conteneur')
                r.add_suffix(d)
                g.add(r)
            box.append(g)

    def vol_rm(self, name):
        def done(_): self.df = None; self.toast('Volume supprimé')
        self.confirm('Supprimer ce volume ?', f'{name}\n\nToutes ses données seront perdues. Action irréversible.',
                     'Supprimer', lambda: self.run(lambda: api('DELETE', f'/volumes/{quote(name)}'), done))

    # ── Réseaux ──
    def render_networks(self, box):
        nets = sorted(self.data['networks'], key=lambda n: n['Name'])
        users = {}
        for c in self.data['containers']:
            for n in ((c.get('NetworkSettings') or {}).get('Networks') or {}):
                users.setdefault(n, []).append(cname(c))
        self.wtitle.set_title('Réseaux'); self.wtitle.set_subtitle(f'{len(nets)} réseaux')
        vis = [n for n in nets if self.match(n['Name'], n['Driver'], *users.get(n['Name'], []))]
        if not vis: return self.empty(box, 'network-wired-symbolic', 'Aucun réseau')
        g = Adw.PreferencesGroup(title='Réseaux')
        for n in vis:
            u = users.get(n['Name'], [])
            subnets = [c.get('Subnet') for c in ((n.get('IPAM') or {}).get('Config') or []) if c.get('Subnet')]
            r = row(n['Name'], ' · '.join([n['Driver'], *subnets,
                                           f"{len(u)} conteneur{'s' if len(u) > 1 else ''}" if u else 'aucun conteneur']),
                    tooltip_text='\n'.join(u) or None)
            r.add_prefix(dot('running' if u else None))
            if n['Name'] not in ('bridge', 'host', 'none'):
                d = btn('user-trash-symbolic', 'Supprimer le réseau', 'win.net-rm', n['Id'])
                if u: d.set_sensitive(False)
                r.add_suffix(d)
            g.add(r)
        box.append(g)

    def net_rm(self, nid):
        self.run(lambda: api('DELETE', f'/networks/{nid}'), lambda _: self.toast('Réseau supprimé'))

    # ── Système ──
    def render_system(self, box):
        v = self.data['version'] or {}
        self.wtitle.set_title('Système'); self.wtitle.set_subtitle(f"Docker {v.get('Version', '')}")
        df = self.df
        if df is None:
            box.append(hbox(Spinner(), Gtk.Label(label="Calcul de l'espace disque… (quelques secondes)",
                                                     css_classes=['dim-label']), spacing=12))
        else:
            imgs, vols = df.get('Images') or [], df.get('Volumes') or []
            ctrs, cache = df.get('Containers') or [], df.get('BuildCache') or []
            vs = lambda v: max((v.get('UsageData') or {}).get('Size', 0), 0)
            stats = [
                ('unused-images', 'Images', df.get('LayersSize') or sum(i['Size'] for i in imgs), sum(i['Size'] for i in imgs if not i.get('Containers'))),
                ('containers', 'Conteneurs (couches écrites)', sum(c.get('SizeRw', 0) for c in ctrs),
                 sum(c.get('SizeRw', 0) for c in ctrs if c['State'] != 'running')),
                ('volumes', 'Volumes', sum(vs(v) for v in vols),
                 sum(vs(v) for v in vols if not (v.get('UsageData') or {}).get('RefCount'))),
                ('build', 'Cache de build', sum(b['Size'] for b in cache),
                 sum(b['Size'] for b in cache if not b.get('InUse'))),
            ]
            total, rec = sum(s[2] for s in stats), sum(s[3] for s in stats)
            head = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, halign=Gtk.Align.START)
            head.append(Gtk.Label(label=hsize(total), css_classes=['big'], xalign=0))
            head.append(Gtk.Label(label=f'occupés par Docker · {hsize(rec)} récupérables',
                                  css_classes=['dim-label'], xalign=0))
            box.append(head)
            g = Adw.PreferencesGroup(title='Espace disque')
            for key, title, size, reclaim in stats:
                r = row(title, f'{hsize(size)} · {hsize(reclaim)} récupérables')
                bar = Gtk.ProgressBar(fraction=size / total if total else 0, valign=Gtk.Align.CENTER,
                                      width_request=120, tooltip_text=f"{size / total:.0%} de l'espace Docker"
                                      if total else None)
                r.add_suffix(bar)
                b = Gtk.Button(label='Nettoyer', valign=Gtk.Align.CENTER, sensitive=reclaim > 0,
                               css_classes=['flat'])
                b.connect('clicked', lambda *_, k=key, t=title: self.prune(k, f'Nettoyer : {t} ?', PRUNE_TXT[k]))
                r.add_suffix(b)
                g.add(r)
            box.append(g)
        g = Adw.PreferencesGroup(title='Moteur')
        for t, val in [('Version', f"{v.get('Version', '?')} (API {v.get('ApiVersion', '?')})"),
                       ('Système', f"{v.get('Os', '?')}/{v.get('Arch', '?')} · noyau {v.get('KernelVersion', '?')}"),
                       ('Socket', SOCK)]:
            g.add(row(t, val, prop=True))
        box.append(g)

    def prune(self, kind, heading, body):
        path = {'images': '/images/prune', 'containers': '/containers/prune',
                'volumes': '/volumes/prune?' + filters(all=['true']), 'build': '/build/prune',
                'unused-images': '/images/prune?' + filters(dangling=['false'])}[kind]

        def done(r):
            self.df = None
            freed = (r or {}).get('SpaceReclaimed', 0)
            self.toast(f'{hsize(freed)} libérés' if freed else 'Rien à nettoyer')
            self.refresh()
        self.confirm(heading, body, 'Nettoyer', lambda: self.run(lambda: api('POST', path, timeout=900), done))


PRUNE_TXT = {
    'unused-images': 'Toutes les images non utilisées par un conteneur seront supprimées.',
    'containers': 'Tous les conteneurs arrêtés seront supprimés.',
    'volumes': 'Tous les volumes non montés par un conteneur seront supprimés avec leurs données. Irréversible.',
    'build': 'Le cache de build inutilisé sera vidé. Les prochains builds seront plus lents.',
}


ACCENT_15 = Gdk.RGBA(); ACCENT_15.parse('#3584e4')  # bleu Adwaita, Adw < 1.6 sans couleur d'accent


class Spark(Gtk.DrawingArea):
    """Mini-graphe des 60 dernières secondes, échelle automatique (plancher `floor`)."""

    def __init__(self, floor):
        super().__init__(content_width=180, content_height=36, valign=Gtk.Align.CENTER)
        self.floor, self.vals = floor, deque(maxlen=60)
        self.set_draw_func(self.draw)

    def add(self, v):
        self.vals.append(max(v, 0)); self.queue_draw()

    def draw(self, _a, cr, w, h):
        if len(self.vals) < 2: return
        sm = Adw.StyleManager.get_default()
        c = sm.get_accent_color_rgba() if hasattr(sm, 'get_accent_color_rgba') else ACCENT_15
        top, step = max(max(self.vals) * 1.15, self.floor), w / (self.vals.maxlen - 1)
        pts = [(w - (len(self.vals) - 1 - i) * step, h - 1 - v / top * (h - 3)) for i, v in enumerate(self.vals)]
        cr.move_to(pts[0][0], h)
        for x, y in pts: cr.line_to(x, y)
        cr.line_to(w, h); cr.close_path()
        cr.set_source_rgba(c.red, c.green, c.blue, .18); cr.fill()
        cr.move_to(*pts[0])
        for x, y in pts[1:]: cr.line_to(x, y)
        cr.set_source_rgba(c.red, c.green, c.blue, 1); cr.set_line_width(1.5); cr.stroke()


# ── Vue journaux (réutilisée par la page conteneur et la page projet) ─────────────────────
class LogView(Gtk.Box):
    COLORS = ['#3584e4', '#2ec27e', '#e66100', '#9141ac', '#1c71d8', '#26a269', '#c061cb', '#986a44']

    def __init__(self, tail=1000):
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.tail = tail
        self.alive = True; self.conns = []; self.following = set(); self.seen = set()
        self.pending = []; self.flush_id = 0; self.partial = {}; self.prefixes = {}
        self.q = ''; self.only_err = False
        self.buf = Gtk.TextBuffer()
        self.end = self.buf.create_mark('end', self.buf.get_end_iter(), False)
        self.cur = self.buf.create_mark('cur', self.buf.get_start_iter(), True)
        for name, props in (('err', {'foreground': '#e5484d'}), ('warn', {'foreground': '#d97706'}),
                            ('hidden', {'invisible': True}), ('match', {'background': 'rgba(246,211,45,.45)'}),
                            ('current', {'background': 'rgba(255,120,0,.8)'})):
            self.buf.get_tag_table().add(Gtk.TextTag(name=name, **props))
        self.tv = Gtk.TextView(buffer=self.buf, editable=False, cursor_visible=False, monospace=True,
                               wrap_mode=Gtk.WrapMode.WORD_CHAR, css_classes=['logs'],
                               top_margin=12, bottom_margin=12, left_margin=14, right_margin=14)
        self.sw = Gtk.ScrolledWindow(child=self.tv, vexpand=True)

        self.entry = Gtk.SearchEntry(placeholder_text='Rechercher dans les journaux…', hexpand=True)
        self.count = Gtk.Label(css_classes=['dim-label', 'numeric'])
        self.lbar = Gtk.SearchBar(child=Adw.Clamp(maximum_size=680, child=hbox(
            self.entry, self.count, btn('go-up-symbolic', 'Précédent (Maj+Entrée)', cb=lambda: self.goto(False)),
            btn('go-down-symbolic', 'Suivant (Entrée)', cb=lambda: self.goto(True)), spacing=6)))
        self.lbar.connect_entry(self.entry)
        self.entry.connect('search-changed', self.on_search)
        self.entry.connect('activate', lambda *_: self.goto(True))
        self.entry.connect('next-match', lambda *_: self.goto(True))
        self.entry.connect('previous-match', lambda *_: self.goto(False))
        k = Gtk.EventControllerKey()
        k.connect('key-pressed', lambda _c, kv, _k, st: kv in (Gdk.KEY_Return, Gdk.KEY_KP_Enter)
                  and st & Gdk.ModifierType.SHIFT_MASK and (self.goto(False) or True))
        self.entry.add_controller(k)
        self.append(self.lbar); self.append(self.sw)

        self.sbtn = Gtk.ToggleButton(icon_name='system-search-symbolic', tooltip_text='Rechercher (Ctrl+F)')
        self.sbtn.bind_property('active', self.lbar, 'search-mode-enabled',
                                GObject.BindingFlags.BIDIRECTIONAL | GObject.BindingFlags.SYNC_CREATE)
        self.ebtn = Gtk.ToggleButton(icon_name='dialog-warning-symbolic',
                                     tooltip_text='Erreurs et avertissements seulement')
        self.ebtn.connect('toggled', self.on_only_err)

    def buttons(self, toast):
        return [self.sbtn, self.ebtn, btn('edit-copy-symbolic', 'Copier les journaux', cb=lambda: self.copy(toast))]

    def toggle(self):
        self.sbtn.set_active(not self.sbtn.get_active())

    def close(self):
        self.alive = False
        for c in self.conns:
            try: c.sock.shutdown(socket.SHUT_RDWR)
            except Exception: pass

    # Flux
    def prefix(self, cid, label):
        if cid in self.prefixes: return
        tag = f'svc{len(self.prefixes)}'
        self.buf.get_tag_table().add(Gtk.TextTag(name=tag, weight=700,
                                                 foreground=self.COLORS[len(self.prefixes) % len(self.COLORS)]))
        self.prefixes[cid] = (label, tag)

    def sync(self, containers):
        """Suit chaque conteneur ; relance le flux d'un conteneur redémarré."""
        for c in containers:
            cid = c['Id']
            if cid not in self.following and (cid not in self.seen or c['State'] == 'running'): self.follow(cid)

    def follow(self, cid):
        first = cid not in self.seen
        self.seen.add(cid); self.following.add(cid)
        # ponytail: à la reprise après redémarrage on repart de « maintenant » (à la seconde près)
        q = f'tail={self.tail}' if first else f'tail=all&since={int(time.time())}'

        def work():
            try:
                tty = get(f'/containers/{cid}/json')['Config'].get('Tty')
                c, r = _open('GET', f'/containers/{cid}/logs?stdout=1&stderr=1&follow=1&{q}', timeout=None)
                self.conns.append(c)
                if not self.alive: self.close()
                while self.alive:
                    if tty:
                        chunk = r.read1(65536)
                        if not chunk: break
                    else:
                        h = r.read(8)
                        if len(h) < 8: break
                        chunk = r.read(int.from_bytes(h[4:8], 'big'))
                    self.push(chunk.decode(errors='replace'), cid)
            except Exception:
                pass
            if self.partial.get(cid): self.push('\n', cid)
            ui(self.following.discard, cid)
        threading.Thread(target=work, daemon=True).start()

    def push(self, s, cid=None):
        s = ANSI.sub('', s)
        if cid in self.prefixes:  # découpe par ligne pour préfixer chaque ligne par son service
            lines = (self.partial.pop(cid, '') + s).split('\n')
            self.partial[cid] = lines.pop()
            self.pending.extend((cid, l + '\n') for l in lines)
        else:
            self.pending.append((None, s))
        if not self.flush_id: self.flush_id = GLib.timeout_add(60, self.flush)

    def flush(self):
        self.flush_id = 0
        p, self.pending = self.pending, []
        if not p or not self.alive: return False
        adj = self.sw.get_vadjustment()
        stick = adj.get_value() + adj.get_page_size() >= adj.get_upper() - 40
        m = self.buf.create_mark(None, self.buf.get_end_iter(), True)
        if self.prefixes:
            for cid, text in p:
                if cid in self.prefixes:
                    label, tag = self.prefixes[cid]
                    self.buf.insert_with_tags_by_name(self.buf.get_end_iter(), label, tag)
                self.buf.insert(self.buf.get_end_iter(), text)
        else:
            self.buf.insert(self.buf.get_end_iter(), ''.join(t for _, t in p))
        n = self.buf.get_line_count()
        if n > MAX_LINES:
            self.buf.delete(self.buf.get_start_iter(), self.buf.get_iter_at_line(n - MAX_LINES)[1])
        self.classify(self.buf.get_iter_at_mark(m))
        self.buf.delete_mark(m)
        if self.q: self.recount()
        if stick: GLib.idle_add(lambda: self.tv.scroll_to_mark(self.end, 0, False, 0, 0) and False)
        return False

    # Coloration, filtre, recherche
    def classify(self, start):
        """Colore erreurs/avertissements (stack traces indentées incluses) et masque le reste si filtré."""
        it = start.copy(); it.set_line_offset(0)
        end = self.buf.get_end_iter()
        for t in ('err', 'warn', 'hidden'): self.buf.remove_tag_by_name(t, it, end)
        prev, lvl = it.copy(), None
        if prev.backward_line():
            lvl = next((t for t in ('err', 'warn') if prev.has_tag(self.buf.get_tag_table().lookup(t))), None)
        text = self.buf.get_text(it, end, True)
        pos = it.get_offset(); low = text.lower()
        for line in text.splitlines(keepends=True):
            body = line.split(' │ ', 1)[-1] if self.prefixes else line
            if LOG_ERR.search(body): lvl = 'err'
            elif LOG_WARN.search(body): lvl = 'warn'
            elif not (lvl and body[:1] in (' ', '\t')): lvl = None
            if lvl or self.only_err:
                self.buf.apply_tag_by_name(lvl or 'hidden', self.buf.get_iter_at_offset(pos),
                                           self.buf.get_iter_at_offset(pos + len(line)))
            pos += len(line)
        if self.q:
            base, i = it.get_offset(), low.find(self.q)
            while i >= 0:
                self.buf.apply_tag_by_name('match', self.buf.get_iter_at_offset(base + i),
                                           self.buf.get_iter_at_offset(base + i + len(self.q)))
                i = low.find(self.q, i + len(self.q))

    def on_only_err(self, b):
        self.only_err = b.get_active()
        self.classify(self.buf.get_start_iter())
        self.recount()
        GLib.idle_add(lambda: self.tv.scroll_to_mark(self.end, 0, False, 0, 0) and False)

    def on_search(self, e):
        self.q = e.get_text().lower()
        s, end = self.buf.get_bounds()
        for t in ('match', 'current'): self.buf.remove_tag_by_name(t, s, end)
        self.classify(s); self.recount()
        if self.q: self.goto(False, from_end=True)

    def recount(self):
        if not self.q: return self.count.set_label('')
        s, e = self.buf.get_bounds()
        n = self.buf.get_text(s, e, not self.only_err).lower().count(self.q)
        self.count.set_label(f"{n} résultat{'s' if n > 1 else ''}" if n else 'Aucun résultat')

    def goto(self, forward, from_end=False):
        if not self.q: return
        flags = Gtk.TextSearchFlags.CASE_INSENSITIVE | Gtk.TextSearchFlags.VISIBLE_ONLY
        s, e = self.buf.get_bounds()
        cur = self.buf.get_iter_at_mark(self.cur)
        if forward:
            cur.forward_char()
            r = cur.forward_search(self.q, flags, None) or s.forward_search(self.q, flags, None)
        else:
            r = (e if from_end else cur).backward_search(self.q, flags, None) or e.backward_search(self.q, flags, None)
        if not r: return
        self.buf.remove_tag_by_name('current', s, e)
        self.buf.apply_tag_by_name('current', *r)
        self.buf.move_mark(self.cur, r[0])
        self.tv.scroll_to_mark(self.cur, 0.1, True, 0, 0.4)

    def copy(self, toast):
        s, e = self.buf.get_bounds()
        Gdk.Display.get_default().get_clipboard().set(self.buf.get_text(s, e, False))
        toast('Journaux copiés')


# ── Page journaux d'un projet compose ───────────────────────────────────────────────────────
class ProjectLogs(Adw.NavigationPage):
    def __init__(self, win, proj):
        super().__init__(title=f'Journaux · {proj}')
        self.win, self.proj = win, proj
        self.logs = LogView(tail=300)
        self.logs.lbar.set_key_capture_widget(self)
        hb = Adw.HeaderBar(title_widget=Adw.WindowTitle(title=proj, subtitle='Journaux de tous les services'))
        for w in self.logs.buttons(win.toast): hb.pack_start(w)
        tv = Adw.ToolbarView(content=self.logs); tv.add_top_bar(hb)
        self.set_child(tv)
        self.update()

    def update(self):
        cs = sorted(self.win.proj_ctrs(self.proj), key=cname)
        if not cs: return self.win.nav.pop_to_tag('main')
        names = {c['Id']: cname(c).removeprefix(self.proj + '-') for c in cs}
        width = max(map(len, names.values()))
        for cid, n in names.items(): self.logs.prefix(cid, n.ljust(width) + ' │ ')
        self.logs.sync(cs)

    def toggle_search(self):
        self.logs.toggle()

    def close(self):
        self.logs.close()


# ── Explorateur de volume (via un conteneur jetable en lecture seule) ──────────────────────
class VolumeBrowser(Adw.NavigationPage):
    MAX_OPEN = 50_000_000

    def __init__(self, win, vol, title, path='/'):
        super().__init__(title=title if path == '/' else os.path.basename(path.rstrip('/')))
        self.win, self.vol, self.vtitle, self.path = win, vol, title, path
        self.group = Adw.PreferencesGroup()
        self.page = Adw.PreferencesPage(); self.page.add(self.group)
        self.group.add(Spinner(height_request=48))
        hb = Adw.HeaderBar(title_widget=Adw.WindowTitle(title=title, subtitle=path))
        tv = Adw.ToolbarView(content=self.page); tv.add_top_bar(hb)
        self.set_child(tv)
        win.run(self.list, self.fill, self.failed)

    def docker(self, *cmd):
        imgs = {t for i in self.win.data['images'] for t in i.get('RepoTags') or []}
        helper = next((t for t in ('alpine:latest', 'busybox:latest') if t in imgs), 'alpine:latest')
        return ['docker', 'run', '--rm', '--network', 'none', '-v', f'{self.vol}:/v:ro', helper, *cmd]

    def list(self):
        r = subprocess.run(self.docker('find', '/v' + self.path, '-mindepth', '1', '-maxdepth', '1',
                                       '-exec', 'stat', '-c', '%F|%s|%Y|%n', '{}', '+'),
                           capture_output=True, text=True, timeout=120)
        if r.returncode:
            raise DockerError((r.stderr.strip().splitlines() or ['échec'])[-1])
        return [l.split('|', 3) for l in r.stdout.splitlines() if l.count('|') >= 3]

    def failed(self, e):
        self.page.remove(self.group)
        self.page.add(Adw.PreferencesGroup(description=GLib.markup_escape_text(f'Impossible de lire le volume : {e}')))

    def fill(self, entries):
        self.page.remove(self.group)
        if not entries:
            self.set_child_content(Adw.StatusPage(icon_name='folder-symbolic', title='Dossier vide'))
            return
        entries.sort(key=lambda e: (e[0] != 'directory', os.path.basename(e[3]).lower()))
        g = Adw.PreferencesGroup(description=f"{len(entries)} éléments · lecture seule")
        for kind, size, mtime, full in entries:
            name = os.path.basename(full); isdir = kind == 'directory'
            sub = ago(int(mtime)) if isdir else f'{hsize(int(size))} · {ago(int(mtime))}'
            if kind == 'symbolic link': sub = 'lien symbolique · ' + sub
            r = row(name, sub, activatable=isdir or kind == 'regular file' or kind == 'regular empty file')
            r.add_prefix(sym('folder-symbolic' if isdir else 'text-x-generic-symbolic'))
            if isdir:
                r.add_suffix(sym('go-next-symbolic'))
                r.connect('activated', lambda _r, n=name: self.win.nav.push(
                    VolumeBrowser(self.win, self.vol, self.vtitle, self.path + n + '/')))
            else:
                r.connect('activated', lambda _r, n=name, sz=int(size): self.open_file(n, sz))
            g.add(r)
        self.page.add(g)

    def set_child_content(self, w):
        self.get_child().set_content(w)

    def open_file(self, name, size):
        if size > self.MAX_OPEN: return self.win.toast(f'Fichier trop gros pour être ouvert ({hsize(size)})')
        dest_dir = os.path.join(GLib.get_user_cache_dir(), 'dockdeck', self.vol + self.path)
        dest = os.path.join(dest_dir, name)

        def work():
            r = subprocess.run(self.docker('cat', '/v' + self.path + name), capture_output=True, timeout=120)
            if r.returncode: raise DockerError(r.stderr.decode(errors='replace').strip() or 'lecture impossible')
            os.makedirs(dest_dir, exist_ok=True)
            if os.path.exists(dest): os.chmod(dest, 0o644)
            with open(dest, 'wb') as f: f.write(r.stdout)
            os.chmod(dest, 0o444)  # copie : la modifier ne changerait pas le volume
            return dest

        def ok(path):
            Gtk.FileLauncher(file=Gio.File.new_for_path(path)).launch(self.win, None, None, None)
            self.win.toast('Copie ouverte en lecture seule')
        self.win.run(work, ok)

    def update(self): pass
    def toggle_search(self): pass
    def close(self): pass


# ── Page détail d'un conteneur ──────────────────────────────────────────────────────────────
class Detail(Adw.NavigationPage):
    def __init__(self, win, cid):
        c = win.find(cid)
        super().__init__(title=cname(c) if c else cid[:12])
        self.win, self.cid = win, cid
        self.alive = True; self.conns = []; self.stats_on = False

        self.stack = stack = Adw.ViewStack()
        self.logs = LogView()
        self.logs.lbar.set_key_capture_widget(self)
        stack.add_titled_with_icon(self.logs, 'logs', 'Journaux', 'utilities-terminal-symbolic')

        self.info = Adw.PreferencesPage()
        res = Adw.PreferencesGroup(title='Ressources (en direct)')
        self.stat_rows = {}
        self.prev_net = None
        for k, t, floor in (('cpu', 'Processeur', 5), ('mem', 'Mémoire', 50e6), ('net', 'Réseau', 10e3)):
            r = row(t, '—', prop=True)
            r.spark = Spark(floor); r.add_suffix(r.spark)
            self.stat_rows[k] = r; res.add(r)
        self.info.add(res)
        self.groups = []
        stack.add_titled_with_icon(self.info, 'info', 'Détails', 'dialog-information-symbolic')

        hb = Adw.HeaderBar(title_widget=Adw.ViewSwitcher(stack=stack, policy=Adw.ViewSwitcherPolicy.WIDE))
        self.actions = Adw.Bin(); hb.pack_end(self.actions)
        for w in self.logs.buttons(win.toast): hb.pack_start(w)
        tv = Adw.ToolbarView(content=stack); tv.add_top_bar(hb)
        self.set_child(tv)
        self.update()
        win.run(lambda: get(f'/containers/{cid}/json'), self.fill_info)

    def update(self):
        c = self.win.find(self.cid)
        if not c:
            self.win.nav.pop_to_tag('main'); return
        b = self.win.ctr_buttons(c, menu=False)
        if c['State'] == 'running' and c['Id'] not in self.win.busy:
            b.prepend(btn('utilities-terminal-symbolic', 'Ouvrir un terminal', 'win.ctr-shell', self.cid))
        b.append(btn('user-trash-symbolic', 'Supprimer', 'win.ctr-rm', self.cid))
        self.actions.set_child(b)
        self.logs.sync([c])
        if c['State'] == 'running' and not self.stats_on: self.start_stats()

    def toggle_search(self):
        self.stack.set_visible_child_name('logs')
        self.logs.toggle()

    def close(self):
        self.alive = False
        self.logs.close()
        for c in self.conns:
            try: c.sock.shutdown(socket.SHUT_RDWR)
            except Exception: pass

    def stream(self, path):
        c, r = _open('GET', path, timeout=None)
        self.conns.append(c)
        if not self.alive: self.close()
        return r

    # Stats
    def start_stats(self):
        self.stats_on = True

        def work():
            try:
                r = self.stream(f'/containers/{self.cid}/stats?stream=1')
                while self.alive and (line := r.readline()):
                    ui(self.show_stats, json.loads(line))
            except Exception:
                pass
            ui(setattr, self, 'stats_on', False)
        threading.Thread(target=work, daemon=True).start()

    def show_stats(self, s):
        if not self.alive: return
        d = parse_stats(s, self.prev_net)
        self.prev_net = d
        if not d:  # conteneur arrêté
            for r in self.stat_rows.values(): r.set_subtitle('—')
            return
        self.stat_rows['cpu'].set_subtitle(pct(d['cpu']) + f" · {d['ncpu']} cœurs")
        self.stat_rows['cpu'].spark.add(d['cpu'])
        self.stat_rows['mem'].set_subtitle(f"{hsize(d['mem'])} / {hsize(d['lim'])}")
        self.stat_rows['mem'].spark.add(d['mem'])
        if d['rated']:
            self.stat_rows['net'].set_subtitle(f"↓ {hsize(d['rrx'])}/s   ↑ {hsize(d['rtx'])}/s   "
                                               f"(total ↓ {hsize(d['rx'])} ↑ {hsize(d['tx'])})")
            self.stat_rows['net'].spark.add(d['net'])

    # Infos
    def fill_info(self, j):
        if not self.alive: return
        for g in self.groups: self.info.remove(g)
        self.groups = []
        cfg, hc, ns = j['Config'], j['HostConfig'], j['NetworkSettings']
        L = cfg.get('Labels') or {}

        def group(title, rows):
            if not rows: return
            g = Adw.PreferencesGroup(title=title)
            for r in rows: g.add(r)
            self.info.add(g); self.groups.append(g)

        cmd = ' '.join((cfg.get('Entrypoint') or []) + (cfg.get('Cmd') or []))
        gen = [row('Image', cfg['Image'], True), row('ID', j['Id'][:12], True),
               row('État', j['State']['Status'] + (f" · santé : {j['State']['Health']['Status']}"
                                                   if j['State'].get('Health') else ''), True),
               row('Créé', fmt_date(j['Created']), True),
               row('Démarré', fmt_date(j['State'].get('StartedAt')), True)]
        if cmd: gen.append(row('Commande', cmd, True))
        gen.append(row('Redémarrage auto', (hc.get('RestartPolicy') or {}).get('Name') or 'no', True))
        if L.get(P): gen.append(row('Compose', f"{L[P]} / {L.get(S, '')}", True))
        if L.get(CF): gen.append(row('Fichier compose', tilde(L[CF]), True))
        group('Général', gen)

        ports = []
        for cport, binds in sorted((ns.get('Ports') or {}).items()):
            if not binds:
                ports.append(row(cport, 'non publié', True)); continue
            for b in binds:
                if b['HostIp'] == '::': continue  # doublon IPv6
                r = row(cport, f"{b['HostIp'] or '0.0.0.0'}:{b['HostPort']}", True)
                r.add_suffix(btn('adw-external-link-symbolic', 'Ouvrir dans le navigateur',
                                 cb=lambda p=b['HostPort']: open_uri(self.win, f'http://localhost:{p}')))
                ports.append(r)
        group('Ports', ports)

        mounts = []
        for m in j.get('Mounts') or []:
            src = m.get('Name') or m.get('Source', '')
            r = row(m['Destination'], f"{m['Type']} · {tilde(src)}" + ('' if m.get('RW') else ' · lecture seule'), True)
            if m['Type'] == 'bind' and os.path.isdir(m.get('Source', '')):
                r.add_suffix(btn('folder-open-symbolic', 'Ouvrir le dossier',
                                 cb=lambda p=m['Source']: open_dir(self.win, p)))
            mounts.append(r)
        group('Montages', mounts)

        group('Réseaux', [row(n, ' · '.join(x for x in (v.get('IPAddress'), v.get('Gateway') and 'passerelle '
                          + v['Gateway']) if x) or '—', True) for n, v in (ns.get('Networks') or {}).items()])

        env = cfg.get('Env') or []
        if env:
            ex = Adw.ExpanderRow(title='Variables', subtitle=f'{len(env)} variables')
            for e in sorted(env):
                k, _, v = e.partition('=')
                ex.add_row(row(k, v or '""', True))
            group("Environnement", [ex])


# ── App ─────────────────────────────────────────────────────────────────────────────────────
class App(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)

    def do_startup(self):
        Adw.Application.do_startup(self)
        css = CSS if Adw.get_minor_version() >= 6 else \
            re.sub(r'var\(--([a-z-]+)\)', lambda m: '@' + m[1].replace('-', '_'), CSS)  # Adw 1.5 : @named_color
        p = Gtk.CssProvider(); p.load_from_string(css)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), p,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        q = Gio.SimpleAction(name='quit'); q.connect('activate', lambda *_: self.quit())
        self.add_action(q); self.set_accels_for_action('app.quit', ['<Ctrl>q'])
        o = Gio.SimpleAction(name='open-ctr', parameter_type=GLib.VariantType('s'))
        o.connect('activate', lambda _a, v: self.open_ctr(v.get_string()))
        self.add_action(o)
        Gtk.Window.set_default_icon_name(APP_ID)

    def open_ctr(self, cid):
        w = self.get_active_window() or Win(self)
        w.present()
        if w.find(cid): w.open_detail(cid)

    def do_activate(self):
        (self.get_active_window() or Win(self)).present()


if __name__ == '__main__':
    import sys
    sys.exit(App().run(sys.argv))
