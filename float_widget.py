#!/usr/bin/env python3
"""桌面行情小浮窗：置顶显示自选股的价格、涨跌幅和当日走势线。

数据来自本机行情服务（skhynix-live，http://127.0.0.1:8765），浮窗本身不访问外部接口。
操作：左键拖动移动位置；双击某只股票打开行情网页；右键菜单添加/移除股票、开关走势线、退出。
由 systemd 用户服务 stock-float.service 运行，在行情网页右上角的"桌面浮窗"开关里打开/关闭。
自选列表和位置保存在 ~/.config/stock-float/config.json。
"""
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import cairo
import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gdk, GLib, Gtk  # noqa: E402

SERVER = "http://127.0.0.1:8765"
CONF_DIR = Path.home() / ".config" / "stock-float"
CONFIG = CONF_DIR / "config.json"
DEFAULT = {"symbols": ["000660", "SKHY.O", "MU.O", "NVDA.O", "ANT.O"], "spark": True, "x": None, "y": None}
QUOTE_EVERY = 5      # 秒
SPARK_EVERY = 60
TZ_LABEL = {"KR": "KST", "US": "ET"}
UNIT = {"KRW": "韩元", "USD": "美元"}

# 深色卡片配色（与行情网页深色模式一致；红涨绿跌）
UP, DOWN, FLAT = (0.902, 0.404, 0.404), (0.047, 0.639, 0.047), (0.765, 0.761, 0.718)
CSS = b"""
.card { background-color: rgba(26,26,25,0.97); border-radius: 12px; border: 1px solid rgba(255,255,255,0.12); }
.row { border-radius: 6px; padding: 2px 4px; }
.row.hover { background-color: rgba(255,255,255,0.07); }
.name { color: #ffffff; font-size: 12px; }
.code { color: #898781; font-size: 9px; }
.price { color: #ffffff; font-size: 13px; font-weight: 600; font-feature-settings: "tnum"; }
.pct { font-size: 13px; font-weight: 600; font-feature-settings: "tnum"; }
.tag { color: #c3c2b7; font-size: 10px; font-feature-settings: "tnum"; }
.up { color: #e66767; }
.down { color: #0ca30c; }
.flat { color: #c3c2b7; }
.status { color: #898781; font-size: 10px; }
"""

_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 本机服务，不走代理


def api(path, timeout=25):
    with _opener.open(SERVER + path, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def load_config():
    try:
        cfg = {**DEFAULT, **json.loads(CONFIG.read_text(encoding="utf-8"))}
    except (OSError, ValueError):
        cfg = dict(DEFAULT)
    cfg["symbols"] = list(dict.fromkeys(cfg["symbols"]))
    return cfg


def save_config(cfg):
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def fmt_price(v, market):
    if v is None:
        return "—"
    return f"{v:,.0f}" if market == "KR" else f"{v:,.2f}"


def fmt_pct(v):
    if v is None:
        return "—"
    return f"{'+' if v > 0 else '−' if v < 0 else ''}{abs(v):.2f}%"


def arrow(v):
    return "▲" if v and v > 0 else "▼" if v and v < 0 else ""


def dir_class(v):
    return "up" if v and v > 0 else "down" if v and v < 0 else "flat"


def ext_tag(q):
    """非盘中时段的简短标签：盘前/盘后价格涨跌，或收盘。"""
    e = q.get("ext")
    if q.get("marketStatus") == "OPEN":
        return None, None
    if e and e.get("session") in ("pre", "after") and e.get("price"):
        label = ("NXT" if q["market"] == "KR" else "") + ("盘前" if e["session"] == "pre" else "盘后")
        live = "● " if e.get("status") == "OPEN" else ""   # 圆点 = 该时段正在交易
        return f"{live}{label} {fmt_pct(e.get('changePct'))}", e.get("changePct")
    return "收盘", None


class Row(Gtk.EventBox):
    def __init__(self, win, sym, groups):
        super().__init__()
        self.win, self.sym, self.quote, self.spark = win, sym, None, None
        self.add_events(Gdk.EventMask.ENTER_NOTIFY_MASK | Gdk.EventMask.LEAVE_NOTIFY_MASK)
        box = Gtk.Box(spacing=10)
        box.get_style_context().add_class("row")
        self.box = box
        self.add(box)

        names = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.name = Gtk.Label(label=sym, xalign=0)
        self.name.get_style_context().add_class("name")
        self.code = Gtk.Label(label=sym.split(".")[0], xalign=0)
        self.code.get_style_context().add_class("code")
        names.pack_start(self.name, False, False, 0)
        names.pack_start(self.code, False, False, 0)
        self.price = Gtk.Label(label="—", xalign=1)
        self.price.get_style_context().add_class("price")
        self.pct = Gtk.Label(label="", xalign=1)
        self.pct.get_style_context().add_class("pct")
        self.area = Gtk.DrawingArea()
        self.area.set_size_request(60, 22)
        self.area.connect("draw", self.on_draw)
        self.tag = Gtk.Label(label="", xalign=0)
        self.tag.get_style_context().add_class("tag")

        for widget, group in zip((names, self.price, self.pct, self.area, self.tag), groups):
            group.add_widget(widget)
            box.pack_start(widget, False, False, 0)
        self.area.set_no_show_all(not win.cfg["spark"])

        self.connect("enter-notify-event", lambda *_: box.get_style_context().add_class("hover"))
        self.connect("leave-notify-event", self.on_leave)
        self.connect("button-press-event", self.on_press)

    def on_leave(self, _w, event):
        if event.detail != Gdk.NotifyType.INFERIOR:
            self.box.get_style_context().remove_class("hover")

    def on_press(self, *_):
        self.win.pressed_sym = self.sym   # 交给窗口统一处理拖动/双击/右键
        return False

    def set_quote(self, q):
        self.quote = q
        m = q["market"]
        name = q.get("name") or self.sym
        self.name.set_text(name if len(name) <= 10 else name[:9] + "…")
        self.code.set_text(f"{self.sym.split('.')[0]} · {'韩股' if m == 'KR' else '美股'}")
        self.price.set_text(fmt_price(q.get("price"), m))
        chg = q.get("changePct")
        self.pct.set_text(f"{arrow(chg)} {fmt_pct(chg)}")
        for c in ("up", "down", "flat"):
            self.pct.get_style_context().remove_class(c)
        self.pct.get_style_context().add_class(dir_class(chg))
        text, ext_chg = ext_tag(q)
        self.tag.set_text(text or "")
        for c in ("up", "down", "flat"):
            self.tag.get_style_context().remove_class(c)
        if ext_chg is not None:
            self.tag.get_style_context().add_class(dir_class(ext_chg))

        tz = ZoneInfo(q["tz"])
        try:
            t = datetime.fromisoformat(re.sub(r"\.\d+", "", q["tradedAt"]))   # 小数秒位数不固定，去掉
            when = f"{t.astimezone(tz):%m-%d %H:%M} {TZ_LABEL[m]} · 北京 {t.astimezone(ZoneInfo('Asia/Shanghai')):%H:%M}"
        except (KeyError, TypeError, ValueError):
            when = "—"
        unit = UNIT.get(q.get("currency"), "")
        lines = [
            f"{name}  {self.sym}",
            f"现价 {fmt_price(q.get('price'), m)} {unit}   {arrow(q.get('change'))} "
            f"{fmt_price(abs(q['change']), m) if q.get('change') is not None else '—'} ({fmt_pct(chg)})",
            f"今开 {fmt_price(q.get('open'), m)}   最高 {fmt_price(q.get('high'), m)}   "
            f"最低 {fmt_price(q.get('low'), m)}   前收 {fmt_price(q.get('prevClose'), m)}",
        ]
        e = q.get("ext")
        if e and e.get("session") in ("pre", "after") and e.get("price"):
            lines.append(f"{'盘前' if e['session'] == 'pre' else '盘后'} {fmt_price(e['price'], m)} "
                         f"({fmt_pct(e.get('changePct'))})  {'进行中' if e.get('status') == 'OPEN' else '已结束'}")
        lines.append(f"正常时段最新成交 {when}")
        lines.append("双击打开行情网页")
        self.set_tooltip_text("\n".join(lines))

    def set_spark(self, data):
        self.spark = data
        self.area.queue_draw()

    def on_draw(self, area, cr):
        if not self.spark or len(self.spark[0]) < 2:
            return
        prices, prev = self.spark
        w, h = area.get_allocated_width(), area.get_allocated_height()
        vals = prices + ([prev] if prev else [])
        lo, hi = min(vals), max(vals)
        if hi == lo:
            hi, lo = hi + 1, lo - 1
        pad = 2
        y = lambda v: pad + (hi - v) / (hi - lo) * (h - 2 * pad)
        x = lambda i: pad + i / (len(prices) - 1) * (w - 2 * pad)
        if prev:   # 前收参考线
            cr.set_source_rgba(1, 1, 1, 0.25)
            cr.set_line_width(1)
            cr.set_dash([2, 2])
            cr.move_to(pad, round(y(prev)) + 0.5)
            cr.line_to(w - pad, round(y(prev)) + 0.5)
            cr.stroke()
            cr.set_dash([])
        ref = prev or prices[0]
        color = UP if prices[-1] > ref else DOWN if prices[-1] < ref else FLAT
        cr.set_source_rgb(*color)
        cr.set_line_width(1.5)
        cr.set_line_join(cairo.LINE_JOIN_ROUND)
        cr.move_to(x(0), y(prices[0]))
        for i, p in enumerate(prices[1:], 1):
            cr.line_to(x(i), y(p))
        cr.stroke()


class FloatWindow(Gtk.Window):
    def __init__(self):
        super().__init__(title="行情浮窗")
        self.cfg = load_config()
        self.rows = {}
        self.pressed_sym = None
        self.drag_from = None
        self.wake = threading.Event()
        self.save_pos_id = 0

        self.set_decorated(False)
        self.set_keep_above(True)
        self.set_skip_taskbar_hint(True)
        self.set_skip_pager_hint(True)
        self.set_type_hint(Gdk.WindowTypeHint.UTILITY)
        self.set_resizable(False)
        self.stick()
        visual = self.get_screen().get_rgba_visual()
        if visual and self.get_screen().is_composited():
            self.set_visual(visual)
            self.set_app_paintable(True)
            self.connect("draw", self.on_bg_draw)

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(self.get_screen(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        card.get_style_context().add_class("card")
        card.set_border_width(8)
        self.add(card)
        self.list = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=1)
        card.pack_start(self.list, False, False, 0)
        self.status = Gtk.Label(label="连接行情服务…", xalign=0)
        self.status.get_style_context().add_class("status")
        self.status.set_margin_start(4)
        self.status.set_margin_top(2)
        card.pack_start(self.status, False, False, 0)

        self.groups = [Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL) for _ in range(5)]
        self.rebuild_rows()

        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK
                        | Gdk.EventMask.POINTER_MOTION_MASK)
        self.connect("button-press-event", self.on_press)
        self.connect("button-release-event", lambda *_: setattr(self, "drag_from", None))
        self.connect("motion-notify-event", self.on_motion)
        self.connect("configure-event", self.on_configure)
        self.connect("destroy", Gtk.main_quit)

        self.show_all()
        if self.cfg.get("x") is not None:
            self.move(self.cfg["x"], self.cfg["y"])
        else:   # 默认放在屏幕右上角、顶栏下面
            geo = Gdk.Display.get_default().get_primary_monitor().get_workarea()
            w, _ = self.get_size()
            self.move(geo.x + geo.width - w - 24, geo.y + 16)

        threading.Thread(target=self.quote_loop, daemon=True).start()
        threading.Thread(target=self.spark_loop, daemon=True).start()

    # ---------- 外观 ----------
    def on_bg_draw(self, _w, cr):
        cr.set_source_rgba(0, 0, 0, 0)
        cr.set_operator(cairo.OPERATOR_SOURCE)   # 窗口底色完全透明，只显示圆角卡片
        cr.paint()
        cr.set_operator(cairo.OPERATOR_OVER)
        return False

    def rebuild_rows(self):
        for child in self.list.get_children():
            self.list.remove(child)
        old = self.rows
        self.rows = {}
        for g in self.groups:
            for w in list(g.get_widgets()):
                g.remove_widget(w)
        for sym in self.cfg["symbols"]:
            row = Row(self, sym, self.groups)
            if sym in old and old[sym].quote:
                row.set_quote(old[sym].quote)
                row.set_spark(old[sym].spark)
            self.rows[sym] = row
            self.list.pack_start(row, False, False, 0)
        self.list.show_all()
        if not self.cfg["symbols"]:
            self.status.set_text("右键 → 添加股票")
        self.resize(1, 1)   # 删除股票后收缩窗口

    # ---------- 数据 ----------
    def fetch_quote(self, sym):
        try:
            return sym, api("/api/quote?sym=" + urllib.parse.quote(sym)), None
        except Exception as exc:
            return sym, None, exc

    def quote_loop(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            while True:
                results = list(pool.map(self.fetch_quote, list(self.cfg["symbols"])))
                GLib.idle_add(self.apply_quotes, results)
                self.wake.wait(QUOTE_EVERY)
                self.wake.clear()

    def apply_quotes(self, results):
        errors = 0
        for sym, q, err in results:
            if q and sym in self.rows:
                self.rows[sym].set_quote(q)
            elif err:
                errors += 1
        now = datetime.now().strftime("%H:%M:%S")
        if results and errors == len(results):
            self.status.set_text(f"⚠ 行情服务未连接（{now}）")
        elif errors:
            self.status.set_text(f"更新 {now} · {errors} 只获取失败")
        else:
            self.status.set_text(f"更新 {now} · 双击打开网页 · 右键菜单")
        return False

    def spark_loop(self):
        while True:
            if self.cfg["spark"]:
                for sym in list(self.cfg["symbols"]):
                    try:
                        s = api(f"/api/series?sym={urllib.parse.quote(sym)}&range=1d", timeout=60)
                        prices = [p["p"] for p in s.get("points", [])]
                        GLib.idle_add(self.apply_spark, sym, (prices, s.get("prevClose")))
                    except Exception:
                        pass
            time.sleep(SPARK_EVERY)

    def apply_spark(self, sym, data):
        if sym in self.rows:
            self.rows[sym].set_spark(data)
        return False

    # ---------- 交互 ----------
    def on_press(self, _w, event):
        sym, self.pressed_sym = self.pressed_sym, None
        if event.button == 1 and event.type == Gdk.EventType._2BUTTON_PRESS:
            self.drag_from = None
            self.open_page(sym)
        elif event.button == 1 and event.type == Gdk.EventType.BUTTON_PRESS:
            self.drag_from = (event.x_root, event.y_root)
        elif event.button == 3:
            self.show_menu(event, sym)
        return True

    def on_motion(self, _w, event):
        if self.drag_from and (abs(event.x_root - self.drag_from[0]) > 4 or abs(event.y_root - self.drag_from[1]) > 4):
            self.drag_from = None
            self.begin_move_drag(1, int(event.x_root), int(event.y_root), event.time)
        return False

    def on_configure(self, *_):
        if self.save_pos_id:
            GLib.source_remove(self.save_pos_id)
        self.save_pos_id = GLib.timeout_add(600, self.save_position)
        return False

    def save_position(self):
        self.save_pos_id = 0
        x, y = self.get_position()
        if (x, y) != (self.cfg.get("x"), self.cfg.get("y")):
            self.cfg["x"], self.cfg["y"] = x, y
            save_config(self.cfg)
        return False

    def open_page(self, sym=None):
        url = SERVER + (f"/?code={urllib.parse.quote(sym)}" if sym else "/")
        subprocess.Popen(["xdg-open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def show_menu(self, event, sym):
        menu = Gtk.Menu()

        def item(label, cb):
            mi = Gtk.MenuItem(label=label)
            mi.connect("activate", lambda *_: cb())
            menu.append(mi)

        if sym:
            name = (self.rows[sym].quote or {}).get("name") or sym
            item(f"打开 {name} 行情页", lambda: self.open_page(sym))
            item(f"移除 {name}", lambda: self.remove_symbol(sym))
            idx = self.cfg["symbols"].index(sym)
            if idx > 0:
                item("上移", lambda: self.move_symbol(sym, -1))
            if idx < len(self.cfg["symbols"]) - 1:
                item("下移", lambda: self.move_symbol(sym, 1))
            menu.append(Gtk.SeparatorMenuItem())
        item("添加股票…", self.add_dialog)
        item("打开行情网页", self.open_page)
        spark = Gtk.CheckMenuItem(label="显示走势线")
        spark.set_active(self.cfg["spark"])
        spark.connect("toggled", lambda mi: self.toggle_spark(mi.get_active()))
        menu.append(spark)
        menu.append(Gtk.SeparatorMenuItem())
        item("退出浮窗", Gtk.main_quit)
        menu.show_all()
        menu.attach_to_widget(self, None)
        menu.popup_at_pointer(event)

    def toggle_spark(self, on):
        self.cfg["spark"] = on
        save_config(self.cfg)
        for row in self.rows.values():
            row.area.set_no_show_all(not on)
            row.area.set_visible(on)
        self.resize(1, 1)

    def remove_symbol(self, sym):
        self.cfg["symbols"].remove(sym)
        save_config(self.cfg)
        self.rebuild_rows()

    def move_symbol(self, sym, step):
        s = self.cfg["symbols"]
        i = s.index(sym)
        s[i], s[i + step] = s[i + step], s[i]
        save_config(self.cfg)
        self.rebuild_rows()

    def add_symbol(self, sym):
        if sym not in self.cfg["symbols"]:
            self.cfg["symbols"].append(sym)
            save_config(self.cfg)
            self.rebuild_rows()
            self.wake.set()

    def add_dialog(self):
        AddDialog(self).show_all()


class AddDialog(Gtk.Window):
    """搜索并添加股票：输入中文名或代码，回车或双击结果添加。"""

    def __init__(self, parent):
        super().__init__(title="添加股票")
        self.parent_win = parent
        self.set_transient_for(parent)
        self.set_keep_above(True)
        self.set_default_size(340, 320)
        self.set_position(Gtk.WindowPosition.MOUSE)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        box.set_border_width(10)
        self.add(box)
        self.entry = Gtk.SearchEntry(placeholder_text="中文名或代码，如 海力士、MU、ANT")
        box.pack_start(self.entry, False, False, 0)
        scroll = Gtk.ScrolledWindow()
        self.results = Gtk.ListBox()
        scroll.add(self.results)
        box.pack_start(scroll, True, True, 0)
        self.hint = Gtk.Label(label="韩股和美股都可以搜", xalign=0)
        box.pack_start(self.hint, False, False, 0)
        self.items = []
        self.timer = 0
        self.entry.connect("search-changed", self.on_changed)
        self.entry.connect("activate", lambda *_: self.pick(0))
        self.results.connect("row-activated", lambda _lb, row: self.pick(row.get_index()))
        self.connect("key-press-event", lambda _w, e: e.keyval == Gdk.KEY_Escape and self.destroy())

    def on_changed(self, entry):
        q = entry.get_text().strip()
        if not q:
            return
        self.hint.set_text("搜索中…")

        def run():
            try:
                items = api("/api/search?q=" + urllib.parse.quote(q))
            except Exception as exc:
                items, err = [], str(exc)
            else:
                err = None
            GLib.idle_add(self.show_results, q, items, err)

        threading.Thread(target=run, daemon=True).start()

    def show_results(self, q, items, err):
        if q != self.entry.get_text().strip():
            return False
        for child in self.results.get_children():
            self.results.remove(child)
        self.items = items
        for it in items:
            label = Gtk.Label(label=f"{it['name']}    {it['sym']} · {it['label']}", xalign=0)
            label.set_margin_top(4)
            label.set_margin_bottom(4)
            self.results.add(label)
        self.results.show_all()
        self.hint.set_text(f"搜索失败：{err}" if err else ("没有找到" if not items else "回车添加第一个，或双击选择"))
        return False

    def pick(self, i):
        if 0 <= i < len(self.items):
            self.parent_win.add_symbol(self.items[i]["sym"])
            self.destroy()


def main():
    CONF_DIR.mkdir(parents=True, exist_ok=True)
    lock = open(CONF_DIR / "lock", "a+")
    try:   # 只允许一个浮窗实例
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("行情浮窗已经在运行")
        sys.exit(0)
    lock.seek(0)
    lock.truncate()
    lock.write(str(os.getpid()))   # 行情服务据此判断浮窗是否在运行
    lock.flush()
    FloatWindow()
    Gtk.main()


if __name__ == "__main__":
    main()
