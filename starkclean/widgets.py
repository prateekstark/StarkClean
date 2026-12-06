"""Custom drawn widgets and ColumnView helpers."""

import math

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("PangoCairo", "1.0")
from gi.repository import Adw, Gdk, GObject, Gtk, Pango, PangoCairo  # noqa: E402

PALETTE = ["#3584e4", "#2ec27e", "#f5c211", "#ff7800", "#e01b24", "#9141ac",
           "#986a44", "#26a269", "#c061cb", "#1c71d8", "#77767b"]


def rgba(hexstr):
    c = Gdk.RGBA()
    c.parse(hexstr)
    return c


def accent():
    try:
        return Adw.StyleManager.get_default().get_accent_color_rgba()
    except Exception:
        return rgba("#3584e4")


def _rounded(cr, x, y, w, h, r):
    r = min(r, h / 2, w / 2)
    cr.new_sub_path()
    cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
    cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
    cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
    cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
    cr.close_path()


class Bar(Gtk.DrawingArea):
    """Thin rounded usage bar."""

    def __init__(self, width=110, height=8):
        super().__init__()
        self.frac = 0.0
        self.color = None
        self.set_content_width(width)
        self.set_content_height(height)
        self.set_valign(Gtk.Align.CENTER)
        self.set_draw_func(self._draw)

    def set_value(self, frac, color=None):
        self.frac = max(0.0, min(1.0, frac))
        self.color = color
        self.queue_draw()

    def _draw(self, _area, cr, w, h):
        fg = self.get_color()
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.12)
        _rounded(cr, 0, 0, w, h, h / 2)
        cr.fill()
        if self.frac <= 0:
            return
        c = self.color or accent()
        cr.set_source_rgba(c.red, c.green, c.blue, 1)
        _rounded(cr, 0, 0, max(h, w * self.frac), h, h / 2)
        cr.fill()


class Donut(Gtk.DrawingArea):
    """Donut chart. segments: [(label, value, Gdk.RGBA)]."""

    def __init__(self, size=230):
        super().__init__()
        self.segments = []
        self.center_title = ""
        self.center_sub = ""
        self.hover = -1
        self.set_content_width(size)
        self.set_content_height(size)
        self.set_draw_func(self._draw)
        motion = Gtk.EventControllerMotion()
        motion.connect("motion", self._on_motion)
        motion.connect("leave", lambda *_: self._set_hover(-1))
        self.add_controller(motion)

    def set_data(self, segments, title, sub):
        self.segments = segments
        self.center_title = title
        self.center_sub = sub
        self.queue_draw()

    def _geometry(self):
        w, h = self.get_width(), self.get_height()
        r = min(w, h) / 2 - 6
        return w / 2, h / 2, r, r * 0.62

    def _on_motion(self, _c, x, y):
        cx, cy, r, ri = self._geometry()
        d = math.hypot(x - cx, y - cy)
        idx = -1
        if ri <= d <= r + 4 and self.segments:
            ang = (math.atan2(y - cy, x - cx) + math.pi / 2) % (2 * math.pi)
            total = sum(v for _, v, _ in self.segments) or 1
            acc = 0
            for i, (_, v, _) in enumerate(self.segments):
                acc += v / total * 2 * math.pi
                if ang <= acc:
                    idx = i
                    break
        self._set_hover(idx)

    def _set_hover(self, idx):
        if idx != self.hover:
            self.hover = idx
            if idx >= 0:
                label, value, _ = self.segments[idx]
                total = sum(v for _, v, _ in self.segments) or 1
                self.set_tooltip_text(f"{label}\n{value / total * 100:.1f}%")
            else:
                self.set_tooltip_text(None)
            self.queue_draw()

    def _draw(self, _area, cr, w, h):
        cx, cy, r, ri = self._geometry()
        total = sum(v for _, v, _ in self.segments)
        fg = self.get_color()
        if total <= 0:
            cr.set_source_rgba(fg.red, fg.green, fg.blue, 0.1)
            cr.arc(cx, cy, r, 0, 2 * math.pi)
            cr.arc_negative(cx, cy, ri, 2 * math.pi, 0)
            cr.fill()
        else:
            a0 = -math.pi / 2
            gap = 0.012 if len(self.segments) > 1 else 0
            for i, (_, v, c) in enumerate(self.segments):
                a1 = a0 + v / total * 2 * math.pi
                if a1 - a0 > gap * 2:
                    grow = 5 if i == self.hover else 0
                    cr.set_source_rgba(c.red, c.green, c.blue, 1)
                    cr.arc(cx, cy, r + grow, a0 + gap, a1 - gap)
                    cr.arc_negative(cx, cy, ri, a1 - gap, a0 + gap)
                    cr.close_path()
                    cr.fill()
                a0 = a1
        layout = PangoCairo.create_layout(cr)
        layout.set_font_description(self.get_pango_context().get_font_description())
        layout.set_alignment(Pango.Alignment.CENTER)
        layout.set_markup(
            f"<span size='x-large' weight='heavy'>{_esc(self.center_title)}</span>\n"
            f"<span size='small' alpha='65%'>{_esc(self.center_sub)}</span>", -1)
        lw, lh = layout.get_pixel_size()
        cr.set_source_rgba(fg.red, fg.green, fg.blue, 1)
        cr.move_to(cx - lw / 2, cy - lh / 2)
        PangoCairo.show_layout(cr, layout)


def _esc(s):
    from gi.repository import GLib
    return GLib.markup_escape_text(s)


class Row(GObject.Object):
    """Generic list item wrapping a scanner Node (or a group header)."""
    __gtype_name__ = "StarkCleanRow"

    def __init__(self, node=None, header=None, group=None, depth=0, tree=False):
        super().__init__()
        self.node = node
        self.header = header
        self.group = group
        self.depth = depth  # indent level in tree pages
        self.tree = tree    # folder rows can be expanded in place


class MarkCheck(Gtk.CheckButton):
    def __init__(self, on_toggle):
        super().__init__()
        self.row = None
        self.binding = False
        self.set_valign(Gtk.Align.CENTER)
        self.connect("toggled", self._toggled)
        self._on_toggle = on_toggle

    def _toggled(self, _b):
        if not self.binding and self.row is not None and self.row.node is not None:
            self._on_toggle(self.row.node, self.get_active())


def _cmp(a, b):
    return Gtk.Ordering.SMALLER if a < b else (Gtk.Ordering.LARGER if a > b else
                                                Gtk.Ordering.EQUAL)


def add_column(view, title, setup, bind, expand=False, key=None, fixed=None, resizable=True):
    f = Gtk.SignalListItemFactory()
    f.connect("setup", lambda _f, li: li.set_child(setup()))
    f.connect("bind", lambda _f, li: bind(li.get_child(), li.get_item()))
    col = Gtk.ColumnViewColumn(title=title, factory=f)
    col.set_expand(expand)
    col.set_resizable(resizable)
    if fixed:
        col.set_fixed_width(fixed)
    if key is not None:
        # Makes the header clickable; ListPage does the actual sorting in Python.
        col.set_sorter(Gtk.CustomSorter.new(lambda a, b, *_: _cmp(key(a), key(b)), None))
    view.append_column(col)
    return col


def label(xalign=0.0, ellipsize=Pango.EllipsizeMode.END, css=None):
    def make():
        lbl = Gtk.Label(xalign=xalign)
        lbl.set_ellipsize(ellipsize)
        for c in css or ():
            lbl.add_css_class(c)
        return lbl
    return make


def icon_label():
    box = Gtk.Box(spacing=8)
    img = Gtk.Image()
    lbl = Gtk.Label(xalign=0)
    lbl.set_ellipsize(Pango.EllipsizeMode.MIDDLE)
    lbl.set_hexpand(True)
    box.append(img)
    box.append(lbl)
    return box
