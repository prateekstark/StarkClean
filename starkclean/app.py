"""StarkClean GTK4 / libadwaita user interface."""

import gc
import os
import stat
import sys
import threading

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from . import APP_ID, APP_NAME, __version__  # noqa: E402
from . import deleter, duplicates, scanner, suggestions  # noqa: E402
from .scanner import ScanCancelled, ScanStats  # noqa: E402
from .util import (CATEGORY_ICONS, category_of, human_age, human_count,  # noqa: E402
                   human_date, human_size)
from .widgets import (PALETTE, Bar, Donut, MarkCheck, Row, add_column,  # noqa: E402
                      icon_label, label, rgba)

MiB = 1024 * 1024
LIST_LIMIT = 20000

CSS = """
.pad { padding: 18px; }
.stat-value { font-size: 20pt; font-weight: 800; }
.stat-caption { opacity: 0.7; }
.risk-pill { border-radius: 999px; padding: 2px 10px; font-weight: 700; font-size: 0.8em; }
.risk-safe { background-color: color-mix(in srgb, var(--success-color) 18%, transparent);
             color: var(--success-color); }
.risk-review { background-color: color-mix(in srgb, var(--warning-color) 22%, transparent);
               color: var(--warning-color); }
.risk-caution { background-color: color-mix(in srgb, var(--error-color) 18%, transparent);
                color: var(--error-color); }
.toolbar-row { padding: 6px 12px; border-bottom: 1px solid var(--border-color); }
.crumb { padding: 2px 8px; min-height: 26px; }
.group-header { font-weight: 800; }
.tree-arrow { min-width: 20px; min-height: 20px; padding: 0; }
.legend-dot { min-width: 12px; min-height: 12px; border-radius: 6px; }
flowboxchild { padding: 0; background: none; }
.hero-title { font-size: 22pt; font-weight: 800; }
""" + "".join(f".dot-{i} {{ background-color: {c}; }}\n" for i, c in enumerate(PALETTE))


def node_icon(node):
    if node.kind == "d":
        return "folder-symbolic"
    if node.kind == "l":
        return "emblem-symbolic-link-symbolic"
    return CATEGORY_ICONS.get(category_of(node.name), "text-x-generic-symbolic")


def reveal(path):
    """Show a file selected in the file manager (falls back to opening its folder)."""
    uri = Gio.File.new_for_path(path).get_uri()
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync("org.freedesktop.FileManager1", "/org/freedesktop/FileManager1",
                      "org.freedesktop.FileManager1", "ShowItems",
                      GLib.Variant("(ass)", ([uri], "")), None, Gio.DBusCallFlags.NONE,
                      3000, None)
    except GLib.Error:
        target = path if os.path.isdir(path) else os.path.dirname(path)
        Gio.AppInfo.launch_default_for_uri(Gio.File.new_for_path(target).get_uri(), None)


def plural(n, noun):
    return f"{human_count(n)} {noun}{'' if n == 1 else 's'}"


def loc(row):
    """Cached parent-folder path of a row's node."""
    v = getattr(row, "_loc", None)
    if v is None:
        p = row.node.parent
        v = p.path() if p is not None else ""
        row._loc = v
    return v


def clear_box(box):
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt


def card(child, title=None):
    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    box.add_css_class("card")
    box.add_css_class("pad")
    if title:
        t = Gtk.Label(label=title, xalign=0)
        t.add_css_class("title-4")
        box.append(t)
    box.append(child)
    return box


class ListPage:
    """A toolbar + ColumnView of Rows with marking, selection and key handling."""

    def __init__(self, win, sortable=True):
        self.win = win
        self.store = Gio.ListStore(item_type=Row)
        self.view = Gtk.ColumnView()
        self.view.add_css_class("data-table")
        # Rows are sorted in Python (one C-level list.sort per change) rather than by a
        # Gtk.SortListModel, which would call a Python comparator ~n·log n times.
        self.sortable = sortable
        self.rows = []
        self.keys = {}  # column -> key function
        self.selection = Gtk.MultiSelection(model=self.store)
        self.view.set_model(self.selection)
        if sortable:
            self.view.get_sorter().connect("changed", lambda *_: self._resort())
        self.view.connect("activate", self._on_activate)
        keys = Gtk.EventControllerKey()
        keys.set_propagation_phase(Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", self._on_key)
        self.view.add_controller(keys)

        self.toolbar = Gtk.Box(spacing=8)
        self.toolbar.add_css_class("toolbar-row")
        scroller = Gtk.ScrolledWindow(vexpand=True, child=self.view)
        self.content = Gtk.Stack()
        self.content.add_named(scroller, "list")
        self.widget = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.widget.append(self.toolbar)
        self.widget.append(self.content)
        self.on_activate = None
        self.on_backspace = None
        self.checks = []  # live checkbox widgets (GTK recycles them across rows)
        self.open = set()     # ids of expanded folders (tree pages)
        self.arrows = []      # live expander buttons (GTK recycles them across rows)
        self.tree = False     # set by pages whose folder rows expand in place

    # ---- tree rows: a folder row expands to its contents, indented below it
    def expandable(self, row):
        return (self.tree and row is not None and row.tree and row.node is not None
                and row.node.kind == "d" and not row.node.gone)

    def child_rows(self, row, limit=5000):
        """Rows for a folder's contents, largest first, plus open subfolders' contents."""
        kids = sorted((c for c in row.node.children or () if not c.gone),
                      key=lambda c: c.asize, reverse=True)[:limit]
        out = []
        for c in kids:
            r = Row(c, group=row.group, depth=row.depth + 1, tree=True)
            out.append(r)
            if id(c) in self.open and c.kind == "d":
                out.extend(self.child_rows(r, limit))
        return out

    def toggle(self, row, expand=None):
        if not self.expandable(row):
            return
        key = id(row.node)
        want = key not in self.open if expand is None else expand
        if want == (key in self.open):
            return
        i = next((i for i, r in enumerate(self.rows) if r is row), None)
        if i is None:
            return
        j = i + 1
        while j < len(self.rows) and self.rows[j].depth > row.depth:
            j += 1
        if want:
            self.open.add(key)
            kids = self.child_rows(row)
        else:
            self.open.discard(key)
            kids = []
        self.rows[i + 1:j] = kids
        self.store.splice(i + 1, j - i - 1, kids)
        # GTK does not rebind an unchanged row: flip its arrow directly.
        for a in self.arrows:
            if a.row is row:
                a.set_icon_name("pan-down-symbolic" if want else "pan-end-symbolic")
        self.selection.select_item(i, True)

    def _selected_row(self):
        bits = self.selection.get_selection()
        if bits.get_size() != 1:
            return None
        return self.selection.get_model().get_item(bits.get_nth(0))

    def add_mark_column(self):
        def setup():
            cb = MarkCheck(self.win.set_marked)
            self.checks.append(cb)
            return cb

        def bind(cb, row):
            cb.binding = True
            cb.row = row
            cb.set_visible(row.node is not None)
            if row.node is not None:
                cb.set_active(id(row.node) in self.win.marked)
            cb.binding = False

        add_column(self.view, "", setup, bind, fixed=44, resizable=False)

    def add_name_column(self, title="Name"):
        def setup():
            box = icon_label()
            arrow = Gtk.Button(icon_name="pan-end-symbolic", has_frame=False,
                               valign=Gtk.Align.CENTER, visible=self.tree,
                               tooltip_text="Show contents")
            arrow.add_css_class("tree-arrow")
            arrow.row = None
            arrow.connect("clicked", lambda b: self.toggle(b.row))
            self.arrows.append(arrow)
            box.prepend(arrow)
            return box

        def bind(box, row):
            arrow = box.get_first_child()
            img, lbl = arrow.get_next_sibling(), box.get_last_child()
            arrow.row = row
            box.set_margin_start(18 * row.depth)
            can = self.expandable(row)
            arrow.set_opacity(1 if can else 0)
            arrow.set_sensitive(can)
            if can:
                arrow.set_icon_name("pan-down-symbolic" if id(row.node) in self.open
                                    else "pan-end-symbolic")
            if row.header is not None:
                img.set_from_icon_name(getattr(row, "icon", "edit-copy-symbolic"))
                lbl.set_text(row.header)
                lbl.set_tooltip_text(None)
                lbl.add_css_class("group-header")
                return
            lbl.remove_css_class("group-header")
            locked = id(row.node) in self.win.locked
            img.set_from_icon_name("changes-prevent-symbolic" if locked else
                                   node_icon(row.node))
            lbl.set_text(row.node.name + ("/" if row.node.kind == "d" else ""))
            lbl.set_tooltip_text(row.node.path() + ("\nNot readable without administrator "
                                                    "access (see the banner above)"
                                                    if locked else ""))
        key = self._sortable(lambda r: r.node.name.lower())
        return self.track_key(add_column(self.view, title, setup, bind, expand=True,
                                         key=key), key)

    def add_text_column(self, title, text, key=None, xalign=0.0, expand=False,
                        ellipsize=Pango.EllipsizeMode.END, numeric=False, dim=False):
        css = (["numeric"] if numeric else []) + (["dim-label"] if dim else [])

        def bind(lbl, row):
            lbl.set_text("" if row.node is None else text(row))
        key = self._sortable(key) if key else None
        return self.track_key(add_column(self.view, title, label(xalign, ellipsize, css), bind,
                                         expand=expand, key=key), key)

    def _sortable(self, key):
        return key if self.sortable else None

    def track_key(self, col, key):
        if key is not None and self.sortable:
            self.keys[col] = key
        return col

    def _sorted(self, rows):
        sorter = self.view.get_sorter()
        col = sorter.get_primary_sort_column() if self.sortable else None
        key = self.keys.get(col)
        if key is None:
            return rows
        desc = sorter.get_primary_sort_order() == Gtk.SortType.DESCENDING
        return sorted(rows, key=key, reverse=desc)

    def _resort(self):
        self.store.splice(0, self.store.get_n_items(), self._sorted(self.rows))

    def set_rows(self, rows):
        self.rows = rows
        self.store.splice(0, self.store.get_n_items(), self._sorted(rows))

    def refresh_marks(self):
        marked = self.win.marked
        for cb in self.checks:
            if cb.row is not None and cb.row.node is not None:
                cb.binding = True
                cb.set_active(id(cb.row.node) in marked)
                cb.binding = False

    def selected_nodes(self):
        bits = self.selection.get_selection()
        model = self.selection.get_model()
        out = []
        for i in range(bits.get_size()):
            row = model.get_item(bits.get_nth(i))
            if row is not None and row.node is not None:
                out.append(row.node)
        return out

    def _on_activate(self, _view, pos):
        row = self.selection.get_model().get_item(pos)
        if row is None or row.node is None:
            return
        if self.expandable(row):
            self.toggle(row)
            return
        if self.on_activate:
            self.on_activate(row.node)
        else:
            reveal(row.node.path())

    def _on_key(self, _c, keyval, _code, state):
        if keyval == Gdk.KEY_space:
            nodes = self.selected_nodes()
            if nodes:
                on = not all(id(n) in self.win.marked for n in nodes)
                for n in nodes:
                    self.win.set_marked(n, on, update=False)
                self.win.marks_changed()
                return True
        elif keyval in (Gdk.KEY_Delete, Gdk.KEY_KP_Delete):
            self.win.request_delete(bool(state & Gdk.ModifierType.SHIFT_MASK))
            return True
        elif keyval in (Gdk.KEY_Right, Gdk.KEY_Left) and self.tree:
            row = self._selected_row()
            if self.expandable(row):
                self.toggle(row, keyval == Gdk.KEY_Right)
                return True
        elif keyval == Gdk.KEY_BackSpace and self.on_backspace:
            self.on_backspace()
            return True
        return False


class Window(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title=APP_NAME)
        self.set_default_size(1320, 860)
        self.result = None
        self.marked = {}
        self.dup_groups = None
        self.dir_groups = []
        self.suggs = []
        self.cwd = None
        self.busy = False
        self.one_fs = False
        self.scan_cancel = None
        self.dup_cancel = None
        self.stats = None
        self.dup_progress = (0.0, "")
        self.sugg_checks = []
        self.locked = set()       # ids of folders that could not be read
        self.dirty = set()        # tabs whose contents are stale (rebuilt when shown)
        self.admin_after_scan = False

        self._install_actions()

        self.toasts = Adw.ToastOverlay()
        tv = Adw.ToolbarView()
        tv.set_top_bar_style(Adw.ToolbarStyle.RAISED)
        self.toasts.set_child(tv)
        self.set_content(self.toasts)

        header = Adw.HeaderBar()
        tv.add_top_bar(header)
        menu = Gio.Menu()
        menu.append("Home Folder", "win.scan-home")
        menu.append("Entire Computer  ( / )", "win.scan-root")
        menu.append("Entire Computer as Administrator…", "win.scan-root-admin")
        menu.append("Choose Folder…", "win.scan-choose")
        self.scan_btn = Adw.SplitButton(menu_model=menu, dropdown_tooltip="Scan a location")
        self.scan_btn.set_child(Adw.ButtonContent(icon_name="folder-open-symbolic", label="Scan"))
        self.scan_btn.set_tooltip_text("Choose a folder to scan (Ctrl+O)")
        self.scan_btn.connect("clicked", lambda *_: self.choose_folder())
        header.pack_start(self.scan_btn)
        header.pack_start(Gtk.Button(icon_name="view-refresh-symbolic",
                                     tooltip_text="Rescan (F5)", action_name="win.rescan"))

        main_menu = Gio.Menu()
        sec = Gio.Menu()
        sec.append("Stay on One Filesystem", "win.one-fs")
        sec.append("Empty Trash…", "win.empty-trash")
        main_menu.append_section(None, sec)
        sec2 = Gio.Menu()
        sec2.append("About StarkClean", "win.about")
        main_menu.append_section(None, sec2)
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=main_menu,
                                       primary=True, tooltip_text="Main Menu"))

        self.win_title = Adw.WindowTitle(title=APP_NAME, subtitle="Disk usage analyzer & cleaner")
        self.switcher = Adw.ViewSwitcher(policy=Adw.ViewSwitcherPolicy.WIDE)
        self.header = header
        header.set_title_widget(self.win_title)

        self.banner = Adw.Banner(button_label="Read with Admin Access…")
        self.banner.connect("button-clicked", lambda *_: self.read_protected())
        tv.add_top_bar(self.banner)

        self.pages = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.pages.add_named(self._build_welcome(), "welcome")
        self.pages.add_named(self._build_scanning(), "scanning")
        self.pages.add_named(self._build_main(), "main")
        tv.set_content(self.pages)
        tv.add_bottom_bar(self._build_mark_bar())

    # ------------------------------------------------------------------ actions
    def _install_actions(self):
        def act(name, cb, param=None):
            a = Gio.SimpleAction.new(name, param)
            a.connect("activate", cb)
            self.add_action(a)
            return a

        act("scan-home", lambda *_: self.start_scan(os.path.expanduser("~")))
        act("scan-root", lambda *_: self.start_scan("/"))
        act("scan-root-admin", lambda *_: self.start_scan("/", admin=True))
        act("read-protected", lambda *_: self.read_protected())
        act("scan-choose", lambda *_: self.choose_folder())
        self.rescan_action = act("rescan", lambda *_: self.result and not self.busy and
                                 self.start_scan(self.result.root.name))
        act("empty-trash", lambda *_: self.confirm_empty_trash())
        act("about", lambda *_: self.show_about())
        act("dup-keep-oldest", lambda *_: self.auto_mark_dups(keep="oldest"))
        act("dup-keep-newest", lambda *_: self.auto_mark_dups(keep="newest"))
        act("dup-keep-shortest", lambda *_: self.auto_mark_dups(keep="shortest"))
        one = Gio.SimpleAction.new_stateful("one-fs", None, GLib.Variant.new_boolean(False))
        one.connect("change-state", self._on_one_fs)
        self.add_action(one)

    def _on_one_fs(self, action, value):
        action.set_state(value)
        self.one_fs = value.get_boolean()

    # ------------------------------------------------------------------ welcome
    def _build_welcome(self):
        sp = Adw.StatusPage(title=APP_NAME, description=(
            "See exactly what is using your disk, find exact duplicates and long-untouched "
            "files, and clean up safely."))
        theme = Gtk.IconTheme.get_for_display(Gdk.Display.get_default())
        sp.set_icon_name(APP_ID if theme.has_icon(APP_ID) else "drive-harddisk-symbolic")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=30)
        btns = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER)
        for text, action, primary in (("Scan Home Folder", "win.scan-home", True),
                                      ("Scan Entire Computer", "win.scan-root", False),
                                      ("Choose Folder…", "win.scan-choose", False)):
            b = Gtk.Button(label=text, action_name=action)
            b.add_css_class("pill")
            if primary:
                b.add_css_class("suggested-action")
            btns.append(b)
        box.append(btns)
        admin = Gtk.Button(halign=Gtk.Align.CENTER, action_name="win.scan-root-admin",
                           tooltip_text="Asks for your password once, then also reads "
                                        "root-only folders. Only the read-only scan runs "
                                        "as root.")
        admin.set_child(Adw.ButtonContent(icon_name="security-high-symbolic",
                                          label="Scan Entire Computer as Administrator…"))
        admin.add_css_class("flat")
        box.append(admin)

        group = Adw.PreferencesGroup(title="Drives",
                                     description="Click a drive to scan it, like ncdu.")
        for mp, fs, total, used, free in scanner.real_mounts():
            row = Adw.ActionRow(title=mp, activatable=True)
            row.set_subtitle(f"{human_size(used)} used of {human_size(total)}  ·  "
                             f"{human_size(free)} free  ·  {fs}")
            row.add_prefix(Gtk.Image(icon_name="drive-harddisk-symbolic"))
            bar = Bar(180, 10)
            frac = used / total if total else 0
            bar.set_value(frac, rgba("#e01b24") if frac > 0.9 else
                          rgba("#ff7800") if frac > 0.75 else None)
            row.add_suffix(bar)
            pct = Gtk.Label(label=f"{frac * 100:.0f}%")
            pct.add_css_class("numeric")
            row.add_suffix(pct)
            row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            row.connect("activated", lambda _r, mp=mp: self.start_scan(mp))
            group.add(row)
        box.append(Adw.Clamp(maximum_size=680, child=group))
        sp.set_child(box)
        return sp

    # ------------------------------------------------------------------ scanning
    def _build_scanning(self):
        self.scan_page = Adw.StatusPage(title="Scanning…", icon_name="system-search-symbolic")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16, halign=Gtk.Align.CENTER)
        spinner = Adw.Spinner()
        spinner.set_size_request(48, 48)
        box.append(spinner)
        self.scan_counts = Gtk.Label()
        self.scan_counts.add_css_class("title-3")
        self.scan_counts.add_css_class("numeric")
        box.append(self.scan_counts)
        self.scan_path = Gtk.Label(ellipsize=Pango.EllipsizeMode.MIDDLE, max_width_chars=80)
        self.scan_path.add_css_class("dim-label")
        box.append(self.scan_path)
        cancel = Gtk.Button(label="Cancel", halign=Gtk.Align.CENTER)
        cancel.add_css_class("pill")
        cancel.connect("clicked", lambda *_: self.scan_cancel and self.scan_cancel.set())
        box.append(cancel)
        self.scan_page.set_child(box)
        return self.scan_page

    def choose_folder(self):
        if self.busy:
            return
        dlg = Gtk.FileDialog(title="Choose a Folder to Scan", modal=True)

        def done(d, res):
            try:
                f = d.select_folder_finish(res)
            except GLib.Error:
                return
            if f and f.get_path():
                self.start_scan(f.get_path())
        dlg.select_folder(self, None, done)

    def start_scan(self, path, admin=False):
        if self.busy:
            self.toast("Please wait for the current operation to finish.")
            return
        if self.dup_cancel:
            self.dup_cancel.set()
        self.busy = True
        self.admin_after_scan = admin
        self.scan_cancel = threading.Event()
        self.stats = ScanStats()
        self.scan_page.set_title(f"Scanning {path}")
        self.scan_counts.set_text("Starting…")
        self.scan_path.set_text("")
        self.header.set_title_widget(self.win_title)
        self.banner.set_revealed(False)
        self.pages.set_visible_child_name("scanning")
        GLib.timeout_add(150, self._scan_tick)
        cancel, stats, one_fs = self.scan_cancel, self.stats, self.one_fs

        def work():
            try:
                res = scanner.scan(path, stats, cancel, one_fs=one_fs)
                stats.current = "Building cleanup suggestions…"
                sugg = suggestions.build(res)
                GLib.idle_add(self._scan_done, res, sugg, None)
            except ScanCancelled:
                GLib.idle_add(self._scan_done, None, None, "Scan cancelled.")
            except Exception as e:  # noqa: BLE001
                GLib.idle_add(self._scan_done, None, None, f"Scan failed: {e}")
        threading.Thread(target=work, daemon=True).start()

    def _scan_tick(self):
        if not self.busy or self.stats is None:
            return False
        s = self.stats
        self.scan_counts.set_text(f"{human_count(s.files)} files  ·  {human_count(s.dirs)} folders"
                                  f"  ·  {human_size(s.bytes)}")
        self.scan_path.set_text(s.current)
        return True

    def _scan_done(self, res, sugg, err):
        self.busy = False
        if err:
            self.toast(err)
            self.pages.set_visible_child_name("main" if self.result else "welcome")
            if self.result:
                self.header.set_title_widget(self.switcher)
            return
        old = self.result
        self.result = res
        self.marked = {}
        self.dup_groups = None
        self.dir_groups = []
        self.suggs = sugg
        self.cwd = res.root
        self.refresh_all()
        if old is not None:
            # Nothing in the UI points at the previous tree any more: free it in the
            # background, cutting its reference cycles so no long GC pause happens.
            threading.Thread(target=scanner.dispose, args=(old,), daemon=True).start()
        # Move the big, long-lived tree out of the GC's view: periodic collections would
        # otherwise walk millions of nodes. Deleted parts are freed via break_cycles().
        gc.freeze()
        self.views.set_visible_child_name("overview")
        self.pages.set_visible_child_name("main")
        self.header.set_title_widget(self.switcher)
        self.set_title(f"{APP_NAME} — {res.root.name}")
        self.toast(f"Scanned {human_count(res.root.files)} files ({human_size(res.root.size)}) "
                   f"in {res.duration:.1f} s")
        if self.admin_after_scan and self.locked:
            self.read_protected()

    def update_locked(self):
        """Refresh the set of unreadable folders and the banner offering admin access."""
        if not self.result:
            return
        nodes = scanner.unreadable_dirs(self.result)
        self.locked = {id(n) for n in nodes}
        if nodes:
            self.banner.set_title(
                f"{human_count(len(nodes))} folder{'s need' if len(nodes) != 1 else ' needs'} "
                "administrator access to read. Sizes are incomplete until they are read.")
            self.banner.set_revealed(True)
        else:
            self.banner.set_revealed(False)

    def read_protected(self):
        """Read folders the scan could not list, through one pkexec password prompt."""
        if not self.result:
            return
        if self.busy:
            self.toast("Please wait for the current operation to finish.")
            return
        targets = scanner.unreadable_dirs(self.result)
        if not targets:
            self.toast("Every folder is already readable.")
            return
        self.busy = True
        self.scan_cancel = threading.Event()
        self.stats = ScanStats()
        self.scan_page.set_title(f"Reading {len(targets)} protected folder"
                                 f"{'s' if len(targets) != 1 else ''} as administrator")
        self.scan_counts.set_text("Waiting for authorization…")
        self.scan_path.set_text("Enter your password in the system dialog.")
        self.header.set_title_widget(self.win_title)
        self.pages.set_visible_child_name("scanning")
        GLib.timeout_add(150, self._scan_tick)
        res, stats, cancel = self.result, self.stats, self.scan_cancel

        def work():
            try:
                n = scanner.graft(res, targets, as_admin=True, stats=stats, cancel=cancel)
                stats.current = "Building cleanup suggestions…"
                sugg = suggestions.build(res, self.dup_groups)
                GLib.idle_add(self._protected_done, n, sugg, None)
            except scanner.AuthCancelled:
                GLib.idle_add(self._protected_done, 0, None,
                              "Administrator access was not granted; protected folders "
                              "were not read.")
            except Exception as e:  # noqa: BLE001
                GLib.idle_add(self._protected_done, 0, None, f"Could not read folders: {e}")
        threading.Thread(target=work, daemon=True).start()

    def _protected_done(self, n, sugg, err):
        self.busy = False
        self.pages.set_visible_child_name("main")
        self.header.set_title_widget(self.switcher)
        if err:
            self.toast(err)
            return
        self.suggs = sugg
        self.refresh_all(keep_view=True)
        self.toast(f"Read {n} protected folder{'s' if n != 1 else ''}: total is now "
                   f"{human_size(self.result.root.size)}")

    # ------------------------------------------------------------------ main views
    def _build_main(self):
        self.views = Adw.ViewStack()
        self.switcher.set_stack(self.views)
        self.views.add_titled_with_icon(self._build_overview(), "overview", "Overview",
                                        "drive-harddisk-symbolic")
        self.views.add_titled_with_icon(self._build_explorer(), "explorer", "Explorer",
                                        "folder-symbolic")
        self.views.add_titled_with_icon(self._build_large(), "large", "Large Files",
                                        "view-sort-descending-symbolic")
        self.views.add_titled_with_icon(self._build_dups(), "dups", "Duplicates",
                                        "edit-copy-symbolic")
        self.views.add_titled_with_icon(self._build_old(), "old", "Old Items",
                                        "document-open-recent-symbolic")
        self.views.add_titled_with_icon(self._build_cleanup(), "cleanup", "Cleanup",
                                        "user-trash-symbolic")
        self.views.connect("notify::visible-child", self._on_view_changed)
        return self.views

    def _on_view_changed(self, *_):
        self._refresh_view(self.views.get_visible_child_name())
        self.refresh_marks()

    # ---- overview
    def _build_overview(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        for m in ("top", "bottom", "start", "end"):
            getattr(outer, f"set_margin_{m}")(24)

        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        self.ov_title = Gtk.Label(xalign=0, ellipsize=Pango.EllipsizeMode.MIDDLE)
        self.ov_title.add_css_class("hero-title")
        self.ov_sub = Gtk.Label(xalign=0)
        self.ov_sub.add_css_class("dim-label")
        hero.append(self.ov_title)
        hero.append(self.ov_sub)
        outer.append(hero)

        self.ov_stats = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE, homogeneous=True,
                                    max_children_per_line=3, min_children_per_line=2,
                                    column_spacing=12, row_spacing=12)
        outer.append(self.ov_stats)

        disk = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        self.ov_disk_bar = Bar(400, 14)
        self.ov_disk_bar.set_hexpand(True)
        self.ov_disk_label = Gtk.Label(xalign=0)
        self.ov_disk_label.add_css_class("dim-label")
        disk.append(self.ov_disk_bar)
        disk.append(self.ov_disk_label)
        self.ov_disk_card = card(disk, "Filesystem")
        outer.append(self.ov_disk_card)

        charts = Gtk.Box(spacing=18, homogeneous=True)
        dbox = Gtk.Box(spacing=18)
        self.ov_donut = Donut(240)
        self.ov_donut.set_valign(Gtk.Align.CENTER)
        dbox.append(self.ov_donut)
        self.ov_legend = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, hexpand=True,
                                 valign=Gtk.Align.CENTER)
        dbox.append(self.ov_legend)
        charts.append(card(dbox, "Largest items here"))
        self.ov_types = Gtk.Grid(column_spacing=12, row_spacing=8)
        charts.append(card(self.ov_types, "By file type"))
        outer.append(charts)

        self.ov_top = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        self.ov_top.add_css_class("boxed-list")
        top_title = Gtk.Label(label="Largest files", xalign=0)
        top_title.add_css_class("title-4")
        outer.append(top_title)
        outer.append(self.ov_top)

        clamp = Adw.Clamp(maximum_size=1200, child=outer)
        return Gtk.ScrolledWindow(child=clamp, vexpand=True)

    def _stat_card(self, value, caption, target=None):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        v = Gtk.Label(label=value, xalign=0)
        v.add_css_class("stat-value")
        v.add_css_class("numeric")
        c = Gtk.Label(label=caption, xalign=0)
        c.add_css_class("stat-caption")
        box.append(v)
        box.append(c)
        if target:
            btn = Gtk.Button(child=box)
            btn.add_css_class("card")
            btn.add_css_class("pad")
            if callable(target):
                btn.connect("clicked", lambda *_: target())
            else:
                btn.connect("clicked", lambda *_: self.views.set_visible_child_name(target))
            return btn
        box.add_css_class("card")
        box.add_css_class("pad")
        return box

    def refresh_overview(self):
        r = self.result
        root = r.root
        self.ov_title.set_text(root.name)
        mode = "one filesystem" if r.one_fs else "all filesystems"
        engine = {"native": "C++ scanner", "find": "find scanner"}.get(r.backend,
                                                                       "Python scanner")
        self.ov_sub.set_text(f"Scanned in {r.duration:.1f} s with the {engine}  ·  {mode}  ·  "
                             f"{len(r.skipped)} mount points skipped")
        clear_box(self.ov_stats)
        safe = sum(s.size for s in self.suggs if s.risk == suggestions.SAFE)
        allr = sum(s.size for s in self.suggs if s.deletable)
        dup = (human_size(duplicates.reclaimable(self.dup_groups, self.dir_groups))
               if self.dup_groups is not None else "Not checked")
        for value, cap, tgt in (
                (human_size(root.size), "Total disk usage", "explorer"),
                (human_count(root.files), "Files", "large"),
                (human_count(root.dirs), "Folders", "explorer"),
                (human_size(safe), f"Safe to clean · {human_size(allr)} possible", "cleanup"),
                (dup, "Wasted by duplicates", "dups"),
                (human_count(len(r.errors)), "Unreadable items", self.show_errors)):
            self.ov_stats.append(self._stat_card(value, cap, tgt))

        try:
            sv = os.statvfs(root.name)
            total = sv.f_blocks * sv.f_frsize
            free = sv.f_bavail * sv.f_frsize
            used = total - sv.f_bfree * sv.f_frsize
            frac = used / total if total else 0
            self.ov_disk_bar.set_value(frac, rgba("#e01b24") if frac > 0.9 else None)
            self.ov_disk_label.set_text(
                f"{human_size(used)} used of {human_size(total)}  ·  {human_size(free)} free  ·  "
                f"this scan accounts for {human_size(root.size)} "
                f"({root.size / used * 100 if used else 0:.0f}% of used space)")
            self.ov_disk_card.set_visible(True)
        except OSError:
            self.ov_disk_card.set_visible(False)

        kids = sorted(root.children, key=lambda n: n.size, reverse=True)
        top = kids[:9]
        rest = sum(n.size for n in kids[9:])
        segs = [(n.name, n.size, rgba(PALETTE[i])) for i, n in enumerate(top)]
        if rest > 0:
            segs.append((f"{len(kids) - 9} others", rest, rgba(PALETTE[10])))
        self.ov_donut.set_data(segs, human_size(root.size), f"{human_count(root.items)} items")
        clear_box(self.ov_legend)
        entries = [(n, i) for i, n in enumerate(top)]
        if rest > 0:
            entries.append((None, 10))
        for n, i in entries:
            b = Gtk.Button()
            b.add_css_class("flat")
            row = Gtk.Box(spacing=8)
            dot = Gtk.Box(valign=Gtk.Align.CENTER)
            dot.add_css_class("legend-dot")
            dot.add_css_class(f"dot-{i}")
            row.append(dot)
            name = Gtk.Label(label=(n.name + ("/" if n.is_dir else "")) if n else
                             f"{len(kids) - 9} others", xalign=0, hexpand=True,
                             ellipsize=Pango.EllipsizeMode.MIDDLE)
            row.append(name)
            sz = Gtk.Label(label=human_size(n.size if n else rest))
            sz.add_css_class("numeric")
            sz.add_css_class("dim-label")
            row.append(sz)
            b.set_child(row)
            if n is not None:
                b.connect("clicked", lambda _b, n=n: self.open_in_explorer(n))
            else:
                b.connect("clicked", lambda *_: self.open_in_explorer(root))
            self.ov_legend.append(b)

        clear_box(self.ov_types)
        types = sorted(r.types.items(), key=lambda kv: kv[1][0], reverse=True)
        biggest = types[0][1][0] if types else 1
        for i, (cat, (size, count)) in enumerate(types):
            img = Gtk.Image(icon_name=CATEGORY_ICONS.get(cat, "text-x-generic-symbolic"))
            name = Gtk.Label(label=cat, xalign=0)
            bar = Bar(200, 10)
            bar.set_hexpand(True)
            bar.set_value(size / biggest if biggest else 0, rgba(PALETTE[i % len(PALETTE)]))
            sz = Gtk.Label(label=human_size(size), xalign=1)
            sz.add_css_class("numeric")
            cnt = Gtk.Label(label=f"{human_count(count)} file{'s' if count != 1 else ''}",
                            xalign=1)
            cnt.add_css_class("dim-label")
            for col, w in enumerate((img, name, bar, sz, cnt)):
                self.ov_types.attach(w, col, i, 1, 1)

        clear_box(self.ov_top)
        for f in r.top_files[:10]:
            if f.gone:
                continue
            row = Adw.ActionRow(title=f.name, subtitle=f.parent.path(), activatable=True,
                                use_markup=False)
            row.connect("activated", lambda _r, p=f.path(): reveal(p))
            row.add_prefix(Gtk.Image(icon_name=node_icon(f)))
            s = Gtk.Label(label=human_size(f.asize))
            s.add_css_class("numeric")
            row.add_suffix(s)
            row.add_suffix(Gtk.Image(icon_name="folder-open-symbolic",
                                     tooltip_text="Show in Files"))
            self.ov_top.append(row)

    # ---- explorer
    def _build_explorer(self):
        p = ListPage(self)
        self.exp = p
        up = Gtk.Button(icon_name="go-up-symbolic", tooltip_text="Parent folder (Backspace)")
        up.connect("clicked", lambda *_: self.explorer_up())
        self.exp_up = up
        p.toolbar.append(up)
        self.crumbs = Gtk.Box(spacing=0)
        cs = Gtk.ScrolledWindow(child=self.crumbs, hexpand=True,
                                vscrollbar_policy=Gtk.PolicyType.NEVER)
        p.toolbar.append(cs)
        self.exp_info = Gtk.Label()
        self.exp_info.add_css_class("dim-label")
        self.exp_info.add_css_class("numeric")
        p.toolbar.append(self.exp_info)
        open_btn = Gtk.Button(icon_name="folder-open-symbolic",
                              tooltip_text="Open this folder in Files")
        open_btn.connect("clicked", lambda *_: self.cwd and reveal(self.cwd.path()))
        p.toolbar.append(open_btn)

        p.add_mark_column()
        p.add_name_column()

        def bind_bar(bar, row):
            parent = row.node.parent
            total = parent.size if parent is not None else row.node.size
            bar.set_value(row.node.size / total if total else 0)
        p.track_key(add_column(p.view, "Usage", lambda: Bar(130, 8), bind_bar, fixed=150,
                               key=lambda r: r.node.size), lambda r: r.node.size)
        size_col = p.add_text_column("Size", lambda r: human_size(r.node.size),
                                     key=lambda r: r.node.size, xalign=1, numeric=True)

        def pct(r):
            par = r.node.parent
            t = par.size if par is not None else 0
            return f"{r.node.size / t * 100:.1f}%" if t else ""
        p.add_text_column("%", pct, key=lambda r: r.node.size, xalign=1, numeric=True, dim=True)
        p.add_text_column("Items", lambda r: human_count(r.node.items) if r.node.is_dir else "",
                          key=lambda r: r.node.items, xalign=1, numeric=True)
        p.add_text_column("Last change", lambda r: human_date(r.node.newest),
                          key=lambda r: r.node.newest, numeric=True)
        p.view.sort_by_column(size_col, Gtk.SortType.DESCENDING)
        p.on_activate = self._explorer_activate
        p.on_backspace = self.explorer_up
        return p.widget

    def _explorer_activate(self, node):
        if node.is_dir:
            self.navigate(node)
        else:
            reveal(node.path())

    def open_in_explorer(self, node):
        self.navigate(node if node.is_dir else node.parent)
        self.views.set_visible_child_name("explorer")

    def explorer_up(self):
        if self.cwd is not None and self.cwd.parent is not None:
            self.navigate(self.cwd.parent)

    def navigate(self, node):
        while node.gone and node.parent is not None:
            node = node.parent
        self.dirty.discard("explorer")
        self.cwd = node
        self.exp.set_rows([Row(c) for c in node.children])
        if node.children:
            self.exp.view.scroll_to(0, None, Gtk.ListScrollFlags.NONE, None)
        self.exp_up.set_sensitive(node.parent is not None)
        self.exp_info.set_text(f"{human_size(node.size)}  ·  {human_count(node.items)} items")
        clear_box(self.crumbs)
        chain = []
        n = node
        while n is not None:
            chain.append(n)
            n = n.parent
        for i, n in enumerate(reversed(chain)):
            if i:
                sep = Gtk.Label(label="›")
                sep.add_css_class("dim-label")
                self.crumbs.append(sep)
            b = Gtk.Button(label=n.name)
            b.add_css_class("flat")
            b.add_css_class("crumb")
            if n is node:
                b.add_css_class("heading")
            b.connect("clicked", lambda _b, n=n: self.navigate(n))
            self.crumbs.append(b)

    # ---- large files
    def _build_large(self):
        p = ListPage(self)
        self.large = p
        tb = p.toolbar
        tb.append(Gtk.Label(label="Larger than"))
        self.large_min = Gtk.SpinButton.new_with_range(1, 1024 * 1024, 10)
        self.large_min.set_value(100)
        self.large_min.connect("value-changed", lambda *_: self.refresh_large())
        tb.append(self.large_min)
        tb.append(Gtk.Label(label="MiB"))
        self.large_search = Gtk.SearchEntry(placeholder_text="Filter by name or path",
                                            hexpand=True)
        self.large_search.connect("search-changed", lambda *_: self.refresh_large())
        tb.append(self.large_search)
        self.large_info = Gtk.Label()
        self.large_info.add_css_class("dim-label")
        tb.append(self.large_info)
        mark = Gtk.Button(label="Mark All Shown")
        mark.connect("clicked", lambda *_: self.mark_all(self.large))
        tb.append(mark)

        p.add_mark_column()
        p.add_name_column()
        p.add_text_column("Location", loc, key=loc, expand=True,
                          ellipsize=Pango.EllipsizeMode.START, dim=True)
        size_col = p.add_text_column("Size", lambda r: human_size(r.node.asize),
                                     key=lambda r: r.node.asize, xalign=1, numeric=True)
        p.add_text_column("Modified", lambda r: human_date(r.node.mtime),
                          key=lambda r: r.node.mtime, numeric=True)
        p.add_text_column("Type", lambda r: category_of(r.node.name),
                          key=lambda r: category_of(r.node.name), dim=True)
        p.view.sort_by_column(size_col, Gtk.SortType.DESCENDING)
        return p.widget

    def refresh_large(self):
        if not self.result:
            return
        items = scanner.large_files(self.result, int(self.large_min.get_value() * MiB),
                                    LIST_LIMIT)
        q = self.large_search.get_text().strip().lower()
        rows = []
        for f in items:
            r = Row(f)
            if q and q not in f.name.lower() and q not in loc(r).lower():
                continue
            rows.append(r)
        self.large.set_rows(rows)
        self.large_info.set_text(f"{human_count(len(rows))} files  ·  "
                                 f"{human_size(sum(r.node.asize for r in rows))}")

    # ---- old items
    def _build_old(self):
        p = ListPage(self)
        self.old = p
        tb = p.toolbar
        tb.append(Gtk.Label(label="Unchanged for more than"))
        self.old_days = Gtk.SpinButton.new_with_range(7, 36500, 30)
        self.old_days.set_value(365)
        self.old_days.connect("value-changed", lambda *_: self.refresh_old())
        tb.append(self.old_days)
        tb.append(Gtk.Label(label="days"))
        self.old_kind = Gtk.DropDown.new_from_strings(["Files", "Folders"])
        self.old_kind.connect("notify::selected", lambda *_: self.refresh_old())
        tb.append(self.old_kind)
        tb.append(Gtk.Label(label="Larger than"))
        self.old_min = Gtk.SpinButton.new_with_range(0, 1024 * 1024, 10)
        self.old_min.set_value(10)
        self.old_min.connect("value-changed", lambda *_: self.refresh_old())
        tb.append(self.old_min)
        tb.append(Gtk.Label(label="MiB"))
        tb.append(Gtk.Box(hexpand=True))
        self.old_info = Gtk.Label()
        self.old_info.add_css_class("dim-label")
        tb.append(self.old_info)
        mark = Gtk.Button(label="Mark All Shown")
        mark.connect("clicked", lambda *_: self.mark_all(self.old))
        tb.append(mark)

        def ts(r):
            return r.node.newest if r.node.is_dir else r.node.mtime

        def sz(r):
            return r.node.size if r.node.is_dir else r.node.asize
        p.add_mark_column()
        p.add_name_column()
        p.add_text_column("Location", loc, key=loc, expand=True,
                          ellipsize=Pango.EllipsizeMode.START, dim=True)
        size_col = p.add_text_column("Size", lambda r: human_size(sz(r)), key=sz, xalign=1,
                                     numeric=True)
        p.add_text_column("Last modified", lambda r: human_date(ts(r)), key=ts, numeric=True)
        p.add_text_column("Untouched for", lambda r: human_age(ts(r)), key=lambda r: -ts(r),
                          xalign=1, numeric=True)
        p.view.sort_by_column(size_col, Gtk.SortType.DESCENDING)
        return p.widget

    def refresh_old(self):
        if not self.result:
            return
        folders = self.old_kind.get_selected() == 1
        items = scanner.old_items(self.result, self.old_days.get_value(),
                                  int(self.old_min.get_value() * MiB), folders, LIST_LIMIT)
        self.old.set_rows([Row(n) for n in items])
        total = sum(n.size if n.is_dir else n.asize for n in items)
        self.old_info.set_text(f"{human_count(len(items))} {'folders' if folders else 'files'}"
                               f"  ·  {human_size(total)}")

    # ---- duplicates
    def _build_dups(self):
        p = ListPage(self, sortable=False)
        p.tree = True
        self.dups = p
        tb = p.toolbar
        tb.append(Gtk.Label(label="Larger than"))
        self.dup_min = Gtk.SpinButton.new_with_range(0, 1024 * 1024, 1)
        self.dup_min.set_value(1)
        tb.append(self.dup_min)
        tb.append(Gtk.Label(label="MiB"))
        self.dup_btn = Gtk.Button(label="Find Duplicates")
        self.dup_btn.add_css_class("suggested-action")
        self.dup_btn.connect("clicked", lambda *_: self.find_dups())
        tb.append(self.dup_btn)
        self.dup_stop = Gtk.Button(label="Stop", visible=False)
        self.dup_stop.connect("clicked", lambda *_: self.dup_cancel and self.dup_cancel.set())
        tb.append(self.dup_stop)
        self.dup_bar = Gtk.ProgressBar(show_text=True, hexpand=True, visible=False,
                                       valign=Gtk.Align.CENTER,
                                       ellipsize=Pango.EllipsizeMode.MIDDLE)
        tb.append(self.dup_bar)
        self.dup_spacer = Gtk.Box(hexpand=True)
        tb.append(self.dup_spacer)
        self.dup_info = Gtk.Label()
        self.dup_info.add_css_class("dim-label")
        tb.append(self.dup_info)
        menu = Gio.Menu()
        menu.append("Keep oldest copy, mark the rest", "win.dup-keep-oldest")
        menu.append("Keep newest copy, mark the rest", "win.dup-keep-newest")
        menu.append("Keep copy with shortest path, mark the rest", "win.dup-keep-shortest")
        self.dup_auto = Gtk.MenuButton(label="Auto-Mark", menu_model=menu, sensitive=False)
        tb.append(self.dup_auto)

        empty = Adw.StatusPage(icon_name="edit-copy-symbolic", title="Find Exact Duplicates",
                               description="Finds identical files and identical folders. "
                                           "Files are grouped by size, then compared by "
                                           "content (BLAKE2 hash); hard links are ignored. "
                                           "Expand a folder to see the duplicates inside.")
        p.content.add_named(empty, "empty")
        none = Adw.StatusPage(icon_name="emblem-ok-symbolic", title="No Duplicates Found",
                              description="No identical files or folders above the size "
                                          "limit.")
        p.content.add_named(none, "none")
        p.content.set_visible_child_name("empty")

        def bind_size(lbl, row):
            if row.header is not None:
                lbl.set_text(f"{human_size(row.group.wasted)} wasted")
            else:
                lbl.set_text(human_size(row.node.asize))

        def modified(r):
            return human_date(r.node.newest if r.node.kind == "d" else r.node.mtime)

        p.add_mark_column()
        p.add_name_column("Name")
        p.add_text_column("Location", loc, expand=True, ellipsize=Pango.EllipsizeMode.START,
                          dim=True)
        add_column(p.view, "Size", label(1.0, Pango.EllipsizeMode.NONE, ["numeric"]), bind_size)
        p.add_text_column("Modified", modified, numeric=True)
        return p.widget

    def find_dups(self):
        if not self.result or self.busy:
            return
        self.busy = True
        self.dup_cancel = threading.Event()
        self.dup_btn.set_sensitive(False)
        self.dup_stop.set_visible(True)
        self.dup_bar.set_visible(True)
        self.dup_spacer.set_visible(False)
        self.dup_bar.set_fraction(0)
        self.dup_progress = (0.0, "Grouping files by size…")
        files, minsize, cancel = self.result.files, int(self.dup_min.get_value() * MiB), \
            self.dup_cancel
        root, locked = self.result.root, set(self.locked)

        def progress(frac, path):
            self.dup_progress = (frac, path)

        def work():
            try:
                groups = duplicates.find_duplicates(files, minsize, progress, cancel)
                self.dup_progress = (0.0, "Looking for identical folders…")
                dirs = duplicates.find_duplicate_dirs(root, minsize,
                                                      duplicates.digests_of(groups),
                                                      locked, progress, cancel)
                sugg = suggestions.build(self.result, groups)
                GLib.idle_add(self._dups_done, (groups, dirs), sugg, None)
            except ScanCancelled:
                GLib.idle_add(self._dups_done, None, None, "Duplicate search stopped.")
            except Exception as e:  # noqa: BLE001
                GLib.idle_add(self._dups_done, None, None, f"Duplicate search failed: {e}")

        def tick():
            if not self.busy:
                return False
            frac, path = self.dup_progress
            self.dup_bar.set_fraction(frac)
            self.dup_bar.set_text(f"{frac * 100:.0f}%  ·  {path}")
            return True
        GLib.timeout_add(150, tick)
        threading.Thread(target=work, daemon=True).start()

    def _dups_done(self, groups, sugg, err):
        self.busy = False
        self.dup_btn.set_sensitive(True)
        self.dup_stop.set_visible(False)
        self.dup_bar.set_visible(False)
        self.dup_spacer.set_visible(True)
        if err:
            self.toast(err)
            return
        groups, dirs = groups
        self.dup_groups = groups
        self.dir_groups = dirs
        self.dups.open.clear()
        self.suggs = sugg
        self.invalidate("dups", "cleanup", "overview")
        found = plural(len(groups), "duplicate file group")
        if dirs:
            found = f"{plural(len(dirs), 'identical folder set')} and {found}"
        self.toast(f"Found {found}, "
                   f"{human_size(duplicates.reclaimable(groups, dirs))} wasted")

    def refresh_dups(self):
        p = self.dups
        if self.dup_groups is None:
            p.set_rows([])
            p.content.set_visible_child_name("empty")
            self.dup_info.set_text("")
            self.dup_auto.set_sensitive(False)
            return
        self.dup_groups = duplicates.prune_groups(self.dup_groups)
        self.dir_groups = duplicates.prune_dir_groups(self.dir_groups)
        # Identical folders first come as one entry each; file groups whose copies all sit
        # inside them are shown there, when a folder is expanded.
        files = duplicates.uncovered_groups(self.dup_groups, self.dir_groups)
        items = sorted(self.dir_groups + files, key=lambda g: g.wasted, reverse=True)[:3000]
        rows = []
        for g in items:
            if isinstance(g, duplicates.DirGroup):
                h = Row(header=f"{len(g.dirs)} identical folders  ·  {human_size(g.size)} "
                               f"each  ·  {human_count(g.files)} files", group=g)
                h.icon = "folder-symbolic"
                rows.append(h)
                for d in g.dirs:
                    r = Row(d, group=g, tree=True)
                    rows.append(r)
                    if id(d) in p.open:
                        rows.extend(p.child_rows(r))
            else:
                rows.append(Row(header=f"{len(g.files)} identical copies  ·  "
                                       f"{human_size(g.size)} each", group=g))
                rows.extend(Row(f, group=g) for f in g.files)
        p.set_rows(rows)
        p.content.set_visible_child_name("list" if rows else "none")
        wasted = duplicates.reclaimable(self.dup_groups, self.dir_groups)
        parts = [plural(len(files), "file group")]
        if self.dir_groups:
            parts.insert(0, plural(len(self.dir_groups), "folder set"))
        self.dup_info.set_text("  ·  ".join(parts) + f"  ·  {human_size(wasted)} wasted")
        self.dup_auto.set_sensitive(bool(rows))

    def auto_mark_dups(self, keep):
        if not self.dup_groups and not self.dir_groups:
            return
        marks = {id(n) for n in duplicates.plan_marks(self.dup_groups or [], self.dir_groups,
                                                      keep)}
        nodes = [d for g in self.dir_groups for d in g.dirs]
        nodes += [f for g in self.dup_groups or [] for f in g.files]
        for n in nodes:
            self.set_marked(n, id(n) in marks, update=False)
        self.marks_changed()

    # ---- cleanup suggestions
    def _build_cleanup(self):
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        for m in ("top", "bottom", "start", "end"):
            getattr(outer, f"set_margin_{m}")(24)
        head = Gtk.Box(spacing=12)
        tb = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4, hexpand=True)
        t = Gtk.Label(label="Cleanup Suggestions", xalign=0)
        t.add_css_class("title-1")
        self.cl_sub = Gtk.Label(xalign=0, wrap=True)
        self.cl_sub.add_css_class("dim-label")
        tb.append(t)
        tb.append(self.cl_sub)
        head.append(tb)
        for text, cb in (("Mark All Safe", lambda *_: self.mark_suggestions({"safe"})),
                         ("Mark All", lambda *_: self.mark_suggestions(None)),
                         ("Unmark All", lambda *_: self.clear_marks())):
            b = Gtk.Button(label=text, valign=Gtk.Align.CENTER)
            if text == "Mark All Safe":
                b.add_css_class("suggested-action")
            b.connect("clicked", cb)
            head.append(b)
        outer.append(head)
        self.cl_groups = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        outer.append(self.cl_groups)
        note = Gtk.Label(wrap=True, xalign=0, label=(
            "Suggestions come from built-in rules: app caches, package caches, build "
            "artefacts, old downloads, duplicates and large files untouched for years. "
            "Items marked Review or Caution may hold data you want, so check them first. "
            "Rows with a terminal icon need a command; use Copy Command and run it in a "
            "terminal."))
        note.add_css_class("dim-label")
        note.add_css_class("caption")
        outer.append(note)
        clamp = Adw.Clamp(maximum_size=1100, child=outer)
        return Gtk.ScrolledWindow(child=clamp, vexpand=True)

    def refresh_cleanup(self):
        clear_box(self.cl_groups)
        self.sugg_checks = []
        self.suggs = [s for s in self.suggs if s.node is None or not s.node.gone]
        total = sum(s.size for s in self.suggs)
        safe = sum(s.size for s in self.suggs if s.risk == suggestions.SAFE)
        self.cl_sub.set_text(f"{len(self.suggs)} suggestions  ·  {human_size(total)} potential "
                             f"savings  ·  {human_size(safe)} safe to clean right away")
        if not self.suggs:
            self.cl_groups.append(Adw.StatusPage(icon_name="emblem-ok-symbolic",
                                                 title="Nothing to Clean",
                                                 description="No cleanup candidates found."))
            return
        meta = {
            suggestions.SAFE: ("Safe to Clean", "Caches and generated files that are "
                               "recreated automatically."),
            suggestions.REVIEW: ("Review Before Deleting", "Probably unneeded, but check "
                                 "that you don't need them."),
            suggestions.CAUTION: ("Use Caution", "Large old files that might still matter."),
        }
        for risk in (suggestions.SAFE, suggestions.REVIEW, suggestions.CAUTION):
            items = [s for s in self.suggs if s.risk == risk]
            if not items:
                continue
            title, desc = meta[risk]
            g = Adw.PreferencesGroup(title=f"{title}  ·  {human_size(sum(s.size for s in items))}",
                                     description=desc)
            for s in items[:400]:
                g.add(self._sugg_row(s))
            if len(items) > 400:
                g.add(Adw.ActionRow(title=f"…and {len(items) - 400} more"))
            self.cl_groups.append(g)

    def _sugg_row(self, s):
        row = Adw.ActionRow(title=s.title, use_markup=False)
        row.set_subtitle(f"{s.reason}\n{s.path}" + (f"\nRun: {s.command}" if s.command else ""))
        row.set_subtitle_lines(3)
        if s.deletable:
            cb = MarkCheck(self.set_marked)
            cb.row = Row(s.node)
            cb.binding = True
            cb.set_active(id(s.node) in self.marked)
            cb.binding = False
            row.add_prefix(cb)
            row.set_activatable_widget(cb)
            self.sugg_checks.append(cb)
        else:
            row.add_prefix(Gtk.Image(icon_name="utilities-terminal-symbolic",
                                     tooltip_text="Needs a terminal command"))
        size = Gtk.Label(label=human_size(s.size))
        size.add_css_class("numeric")
        size.add_css_class("heading")
        row.add_suffix(size)
        pill = Gtk.Label(label=suggestions.RISK_LABELS[s.risk], valign=Gtk.Align.CENTER)
        pill.add_css_class("risk-pill")
        pill.add_css_class(f"risk-{s.risk}")
        row.add_suffix(pill)
        if s.command:
            cp = Gtk.Button(icon_name="edit-copy-symbolic", valign=Gtk.Align.CENTER,
                            tooltip_text=f"Copy command: {s.command}")
            cp.add_css_class("flat")
            cp.connect("clicked", lambda *_: self.copy_text(s.command))
            row.add_suffix(cp)
        show = Gtk.Button(icon_name="folder-open-symbolic", valign=Gtk.Align.CENTER,
                          tooltip_text="Show in Files")
        show.add_css_class("flat")
        show.connect("clicked", lambda *_: reveal(s.path))
        row.add_suffix(show)
        return row

    def mark_suggestions(self, risks):
        for s in self.suggs:
            if s.deletable and (risks is None or s.risk in risks):
                self.set_marked(s.node, True, update=False)
        self.marks_changed()

    # ------------------------------------------------------------------ marking
    def _build_mark_bar(self):
        bar = Gtk.ActionBar()
        self.mark_label = Gtk.Label()
        self.mark_label.add_css_class("heading")
        self.mark_label.add_css_class("numeric")
        bar.pack_start(Gtk.Image(icon_name="object-select-symbolic"))
        bar.pack_start(self.mark_label)
        clear = Gtk.Button(label="Unmark All")
        clear.add_css_class("flat")
        clear.connect("clicked", lambda *_: self.clear_marks())
        bar.pack_start(clear)
        self.trash_btn = Gtk.Button(label="Move to Trash")
        self.trash_btn.add_css_class("suggested-action")
        self.trash_btn.connect("clicked", lambda *_: self.request_delete(False))
        self.del_btn = Gtk.Button(label="Delete Permanently…")
        self.del_btn.add_css_class("destructive-action")
        self.del_btn.connect("clicked", lambda *_: self.request_delete(True))
        bar.pack_end(self.trash_btn)
        bar.pack_end(self.del_btn)
        self.mark_revealer = Gtk.Revealer(child=bar,
                                          transition_type=Gtk.RevealerTransitionType.SLIDE_UP)
        return self.mark_revealer

    def set_marked(self, node, on, update=True):
        if on:
            self.marked[id(node)] = node
        else:
            self.marked.pop(id(node), None)
        if update:
            self.update_mark_bar()

    def effective_marked(self):
        """Marked nodes, minus those inside another marked folder."""
        out = []
        for n in self.marked.values():
            if n.gone:
                continue
            p = n.parent
            while p is not None and id(p) not in self.marked:
                p = p.parent
            if p is None:
                out.append(n)
        return out

    def update_mark_bar(self):
        nodes = self.effective_marked()
        total = sum(n.size for n in nodes)
        self.mark_label.set_text(f"{len(nodes)} item{'s' if len(nodes) != 1 else ''} marked  ·  "
                                 f"{human_size(total)}")
        self.mark_revealer.set_reveal_child(bool(nodes))

    def marks_changed(self):
        self.update_mark_bar()
        self.refresh_marks()

    def refresh_marks(self):
        for p in (self.exp, self.large, self.old, self.dups):
            p.refresh_marks()
        for cb in self.sugg_checks:
            cb.binding = True
            cb.set_active(id(cb.row.node) in self.marked)
            cb.binding = False

    def clear_marks(self):
        self.marked = {}
        self.marks_changed()

    def mark_all(self, page):
        for i in range(page.store.get_n_items()):
            row = page.store.get_item(i)
            if row.node is not None:
                self.set_marked(row.node, True, update=False)
        self.marks_changed()

    def current_list_page(self):
        return {"explorer": self.exp, "large": self.large, "old": self.old,
                "dups": self.dups}.get(self.views.get_visible_child_name())

    # ------------------------------------------------------------------ deletion
    def _precheck(self, nodes):
        """Re-check each item on disk right before deleting.

        Returns (present, gone, changed, need_admin): items that still exist, items already
        gone, items whose type/size/date changed since the scan, and items the current user
        cannot delete (root-owned, unreadable, or in another user's sticky folder).
        """
        uid = os.getuid()
        present, gone, changed, need_admin = [], [], [], []
        for n in nodes:
            p = n.path()
            try:
                st = os.lstat(p)
            except FileNotFoundError:
                gone.append(n)
                continue
            except OSError:
                present.append(n)
                need_admin.append(n)
                continue
            present.append(n)
            mode = st.st_mode
            now = ("d" if stat.S_ISDIR(mode) else "l" if stat.S_ISLNK(mode) else
                   "f" if stat.S_ISREG(mode) else "o")
            if now != n.kind or (n.kind != "d" and (st.st_size != n.asize or
                                                    abs(st.st_mtime - n.mtime) > 1)):
                changed.append(n)
            parent = os.path.dirname(p)
            admin = not os.access(parent, os.W_OK | os.X_OK)
            if not admin:
                try:
                    pst = os.stat(parent)
                    if pst.st_mode & stat.S_ISVTX and uid not in (st.st_uid, pst.st_uid):
                        admin = True  # sticky folder like /tmp: only the owner may delete
                except OSError:
                    admin = True
            if not admin and now == "d":
                if not os.access(p, os.R_OK | os.W_OK | os.X_OK):
                    admin = True
                elif self.locked and any(id(x) in self.locked for x in scanner.iter_subtree(n)):
                    admin = True
            if admin and uid != 0:
                need_admin.append(n)
        return present, gone, changed, need_admin

    def request_delete(self, permanent):
        if self.busy or not self.result:
            return
        nodes = self.effective_marked()
        if not nodes:
            page = self.current_list_page()
            nodes = page.selected_nodes() if page else []
            if not nodes:
                self.toast("Mark items first (checkbox or Space), then delete.")
                return
        allowed, blocked = [], []
        for n in nodes:
            reason = deleter.protection_reason(n.path())
            (blocked if reason else allowed).append((n, reason))
        if blocked:
            self.toast(f"Skipped {len(blocked)} protected item(s): "
                       f"{blocked[0][0].path()} ({blocked[0][1]})")
        allowed = [n for n, _ in allowed]
        if not allowed:
            return

        # Double check against the disk, not just the scan.
        present, gone, changed, need_admin = self._precheck(allowed)
        if not present:
            self.toast(f"{len(gone)} item(s) no longer exist; removed from the list.")
            self.run_delete([], permanent, vanished=gone)
            return
        admin_ids = {id(n) for n in need_admin}
        normal = [n for n in present if id(n) not in admin_ids]

        total = sum(n.size for n in present)
        k = len(present)
        noun = f"{k} item{'s' if k != 1 else ''}"
        heading = f"Permanently delete {noun}?" if permanent else f"Move {noun} to Trash?"
        if need_admin and not normal:
            heading = f"Delete {noun} as administrator?"
        esc = GLib.markup_escape_text
        lines = [f"<b>{human_size(total)}</b> in {noun}:", ""]
        for n in present[:8]:
            lines.append(f"• <tt>{esc(n.path())}</tt>")
        if k > 8:
            lines.append(f"…and {k - 8} more")
        sens = [n for n in present if deleter.is_sensitive(n.path())]
        if sens:
            lines += ["", f"<b>Warning:</b> {len(sens)} item(s) are personal or configuration "
                      f"data, e.g. <tt>{esc(sens[0].path())}</tt>"]
        if changed:
            lines += ["", f"<b>Changed since the scan:</b> {len(changed)} item(s) have a "
                      f"different size or date now, e.g. <tt>{esc(changed[0].path())}</tt>"]
        if gone:
            lines += ["", f"{len(gone)} item(s) no longer exist and will be skipped."]
        if need_admin:
            lines += ["", f"<b>{len(need_admin)} item(s) need administrator rights.</b> "
                      "You will be asked to confirm them separately and enter your password. "
                      "They are deleted permanently (the Trash cannot hold them)."]
        lines += ["", "This cannot be undone." if permanent else
                  "Space is freed only after you empty the Trash."]
        dlg = Adw.AlertDialog(heading=heading, body="\n".join(lines))
        dlg.set_body_use_markup(True)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("go", "Continue…" if need_admin else
                         "Delete Permanently" if permanent else "Move to Trash")
        dlg.set_response_appearance("go", Adw.ResponseAppearance.DESTRUCTIVE if permanent
                                    else Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("cancel" if permanent else "go")
        dlg.set_close_response("cancel")

        def on_resp(_d, r):
            if r != "go":
                return
            if need_admin:
                self.confirm_admin_delete(
                    need_admin,
                    lambda: self.run_delete(normal, permanent, need_admin, gone),
                    (lambda: self.run_delete(normal, permanent, [], gone)) if normal else None)
            else:
                self.run_delete(normal, permanent, [], gone)
        dlg.connect("response", on_resp)
        dlg.present(self)

    def confirm_admin_delete(self, nodes, on_admin, on_skip=None):
        """Second, explicit confirmation before anything is deleted with root rights."""
        esc = GLib.markup_escape_text
        k = len(nodes)
        lines = [f"<b>{human_size(sum(n.size for n in nodes))}</b> in {k} item"
                 f"{'s' if k != 1 else ''} owned by root or another user:", ""]
        for n in nodes[:10]:
            lines.append(f"• <tt>{esc(n.path())}</tt>")
        if k > 10:
            lines.append(f"…and {k - 10} more")
        lines += ["", "They will be deleted <b>permanently</b> with administrator rights after "
                  "you enter your password. Deleting system-owned files can break programs. "
                  "This cannot be undone."]
        dlg = Adw.AlertDialog(heading="Delete as Administrator?", body="\n".join(lines))
        dlg.set_body_use_markup(True)
        dlg.add_response("cancel", "Cancel")
        if on_skip:
            dlg.add_response("skip", "Skip These, Delete the Rest")
        dlg.add_response("admin", "Delete as Administrator")
        dlg.set_response_appearance("admin", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")

        def on_resp(_d, r):
            if r == "admin":
                on_admin()
            elif r == "skip" and on_skip:
                on_skip()
        dlg.connect("response", on_resp)
        dlg.present(self)

    def _set_busy_deleting(self, on, text=""):
        self.busy = on
        self.trash_btn.set_sensitive(not on)
        self.del_btn.set_sensitive(not on)
        if on:
            self.mark_label.set_text(text)

    def run_delete(self, nodes, permanent, admin_nodes=(), vanished=()):
        """Delete nodes as the user and admin_nodes via pkexec, verifying each afterwards."""
        admin_nodes = list(admin_nodes)
        self._set_busy_deleting(True, "Waiting for authorization…" if admin_nodes and not nodes
                                else "Deleting…")
        paths = [n.path() for n in nodes]
        admin_paths = [n.path() for n in admin_nodes]
        total = len(nodes) + len(admin_nodes)

        def progress(i):
            if self.busy:
                self.mark_label.set_text(f"Deleting {i} of {total}…")
            return False

        def work():
            ok, failed = [], []
            for i, (n, p) in enumerate(zip(nodes, paths)):
                try:
                    deleter.delete_path(p, permanent or deleter.in_trash(p))
                except deleter.DeleteError as e:
                    failed.append((n, e))
                else:
                    if os.path.lexists(p):  # verify: never trust a silent success
                        failed.append((n, deleter.DeleteError(p, "Still exists after deletion")))
                    else:
                        ok.append(n)
                GLib.idle_add(progress, i + 1)
            if admin_nodes:
                GLib.idle_add(lambda: self.mark_label.set_text(
                    "Waiting for administrator authorization…") and False)
                success, msg = deleter.delete_as_admin(admin_paths)
                for n, p in zip(admin_nodes, admin_paths):
                    if os.path.lexists(p):
                        failed.append((n, deleter.DeleteError(
                            p, msg or "Still exists after deletion")))
                    else:
                        ok.append(n)
            freed = sum(n.size for n in ok)
            removed = list(ok) + list(vanished)
            for n in removed:
                scanner.remove_node(n)
            if ok or vanished:
                self.result.discard(removed)
                self.result.files = [f for f in self.result.files if not f.gone]
                groups = duplicates.prune_groups(self.dup_groups) if self.dup_groups else \
                    self.dup_groups
                sugg = suggestions.build(self.result, groups)
            else:
                groups, sugg = self.dup_groups, self.suggs
                removed = []
            GLib.idle_add(self._delete_done, ok, failed, freed,
                          permanent or not nodes, groups, sugg, bool(vanished), removed)
        threading.Thread(target=work, daemon=True).start()

    def _delete_done(self, ok, failed, freed, permanent, groups, sugg, changed=False,
                     removed=()):
        self._set_busy_deleting(False)
        self.marked = {k: v for k, v in self.marked.items() if not v.gone}
        self.dup_groups = groups
        self.suggs = sugg
        if ok or changed:
            self.refresh_all(keep_view=True)
            # Views have moved off the deleted nodes: free them without a GC pause.
            for n in removed:
                scanner.break_cycles(n)
        if ok:
            if permanent:
                self.toast(f"Deleted {len(ok)} item(s), freed {human_size(freed)}")
            else:
                t = Adw.Toast(title=f"Moved {len(ok)} item(s) ({human_size(freed)}) to Trash",
                              button_label="Empty Trash", timeout=8)
                t.connect("button-clicked", lambda *_: self.confirm_empty_trash())
                self.toasts.add_toast(t)
        self.update_mark_bar()
        if failed:
            self._show_failures(failed, permanent)

    def _show_failures(self, failed, permanent):
        esc = GLib.markup_escape_text
        lines = []
        for n, e in failed[:10]:
            lines.append(f"• <tt>{esc(e.path)}</tt>\n   {esc(e.message)}")
        if len(failed) > 10:
            lines.append(f"…and {len(failed) - 10} more")
        dlg = Adw.AlertDialog(heading=f"{len(failed)} item(s) could not be deleted",
                              body="\n".join(lines))
        dlg.set_body_use_markup(True)
        dlg.add_response("close", "Close")
        nodes = [n for n, _ in failed if not n.gone]
        perm = [n for n, e in failed if (e.permission or os.path.lexists(e.path)) and not n.gone]
        if not permanent and nodes:
            dlg.add_response("perm", "Delete Permanently")
            dlg.set_response_appearance("perm", Adw.ResponseAppearance.DESTRUCTIVE)
        if perm and os.getuid() != 0:
            dlg.add_response("admin", "Try as Administrator…")
            dlg.set_response_appearance("admin", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_close_response("close")

        def on_resp(_d, r):
            if r == "perm":
                self.request_delete_nodes(nodes)
            elif r == "admin":
                self.confirm_admin_delete(perm, lambda: self.run_delete([], True, perm))
        dlg.connect("response", on_resp)
        dlg.present(self)

    def request_delete_nodes(self, nodes):
        """Permanently delete specific nodes, with the usual double check."""
        saved = self.marked
        self.marked = {id(n): n for n in nodes}
        try:
            self.request_delete(True)
        finally:
            self.marked = {**saved, **self.marked}

    def confirm_empty_trash(self):
        dlg = Adw.AlertDialog(heading="Empty Trash?",
                              body="All items in the Trash will be permanently deleted.")
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("empty", "Empty Trash")
        dlg.set_response_appearance("empty", Adw.ResponseAppearance.DESTRUCTIVE)
        dlg.set_close_response("cancel")

        def resp(_d, r):
            if r != "empty":
                return

            def work():
                ok, err = deleter.empty_trash()
                GLib.idle_add(self._trash_emptied, ok, err)
            threading.Thread(target=work, daemon=True).start()
        dlg.connect("response", resp)
        dlg.present(self)

    def _trash_emptied(self, ok, err):
        if not ok:
            self.toast(f"Could not empty Trash: {err}")
            return
        self.toast("Trash emptied")
        if self.result and not self.busy:
            trash = self.result.find(deleter.TRASH_DIR)
            if trash is not None and trash.children:
                removed = list(trash.children)
                for c in removed:
                    scanner.remove_node(c)
                self.result.discard(removed)
                self.suggs = suggestions.build(self.result, self.dup_groups)
                self.refresh_all(keep_view=True)

    # ------------------------------------------------------------------ misc
    VIEWS = ("overview", "explorer", "large", "old", "dups", "cleanup")

    def refresh_all(self, keep_view=False):
        """Mark every tab stale; rebuild only the visible one now, the rest when shown."""
        self.update_locked()
        self.invalidate(*self.VIEWS)
        self.update_mark_bar()

    def invalidate(self, *names):
        self.dirty.update(names)
        self._refresh_view(self.views.get_visible_child_name())

    def _refresh_view(self, name):
        if name not in self.dirty or self.result is None:
            return
        self.dirty.discard(name)
        if name == "overview":
            self.refresh_overview()
        elif name == "explorer":
            self.navigate(self.cwd or self.result.root)
        elif name == "large":
            self.refresh_large()
        elif name == "old":
            self.refresh_old()
        elif name == "dups":
            self.refresh_dups()
        elif name == "cleanup":
            self.refresh_cleanup()

    def toast(self, text):
        self.toasts.add_toast(Adw.Toast(title=GLib.markup_escape_text(text), timeout=5))

    def copy_text(self, text):
        cb = self.get_clipboard()
        cb.set_content(Gdk.ContentProvider.new_for_bytes(
            "text/plain;charset=utf-8", GLib.Bytes.new(text.encode())))
        self.toast("Command copied to clipboard")

    def show_errors(self):
        if not self.result:
            return
        lines = [f"{p}: {m}" for p, m in self.result.errors[:2000]]
        if self.result.skipped:
            lines += ["", "Skipped mount points:"] + [f"{p}: {m}" for p, m in
                                                      self.result.skipped]
        tv = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.CHAR)
        tv.get_buffer().set_text("\n".join(lines))
        sw = Gtk.ScrolledWindow(child=tv, min_content_height=320, min_content_width=560)
        dlg = Adw.AlertDialog(heading="Unreadable Items",
                              body="StarkClean could not read these paths as your user. "
                                   "Read with Admin Access asks for your password once and "
                                   "reads them with a read-only scan.")
        dlg.set_extra_child(sw)
        dlg.add_response("close", "Close")
        if self.locked:
            dlg.add_response("admin", "Read with Admin Access…")
            dlg.set_response_appearance("admin", Adw.ResponseAppearance.SUGGESTED)
        dlg.connect("response", lambda _d, r: r == "admin" and self.read_protected())
        dlg.present(self)

    def show_about(self):
        about = Adw.AboutDialog(
            application_name=APP_NAME, application_icon=APP_ID, version=__version__,
            developer_name="Stark",
            comments="Disk usage analyzer and cleaner for Ubuntu: ncdu-style explorer, large "
                     "files, exact duplicates, old items and smart cleanup suggestions.",
            license_type=Gtk.License.MIT_X11)
        about.present(self)


class App(Adw.Application):
    def __init__(self, initial_path=None):
        super().__init__(application_id=APP_ID, flags=Gio.ApplicationFlags.NON_UNIQUE)
        self.initial_path = initial_path

    def do_startup(self):
        Adw.Application.do_startup(self)
        # Snap glyphs to whole pixels: with fractional glyph positions, letters in the
        # same word render with uneven brightness on non-HiDPI screens.
        settings = Gtk.Settings.get_default()
        if settings is not None and settings.find_property("gtk-hint-font-metrics"):
            settings.set_property("gtk-hint-font-metrics", True)
        provider = Gtk.CssProvider()
        provider.load_from_string(CSS)
        Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider,
                                                  Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.set_accels_for_action("win.scan-choose", ["<Ctrl>o"])
        self.set_accels_for_action("win.rescan", ["F5", "<Ctrl>r"])
        self.set_accels_for_action("window.close", ["<Ctrl>w"])
        self.set_accels_for_action("app.quit", ["<Ctrl>q"])
        quit_ = Gio.SimpleAction.new("quit", None)
        quit_.connect("activate", lambda *_: self.quit())
        self.add_action(quit_)

    def do_activate(self):
        win = self.get_active_window() or Window(self)
        win.present()
        if self.initial_path:
            path, self.initial_path = self.initial_path, None
            win.start_scan(path)


def main(argv=None):
    argv = argv or sys.argv
    path = None
    if len(argv) > 1 and not argv[1].startswith("-"):
        path = os.path.abspath(os.path.expanduser(argv[1]))
        if not os.path.isdir(path):
            print(f"starkclean: not a directory: {argv[1]}", file=sys.stderr)
            return 2
    return App(path).run([argv[0]])
