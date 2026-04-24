#!/usr/bin/env python3
"""
macOS System Monitor Toolkit
Real-time dashboard: CPU, memory, disk, network, thermals, battery, and processes.
"""

import platform
import re
import subprocess
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Optional

import psutil
from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Container, Horizontal, Vertical, ScrollableContainer
from textual.reactive import reactive
from textual.timer import Timer
from textual.widgets import (
    DataTable,
    Footer,
    Header,
    Label,
    ProgressBar,
    Sparkline,
    Static,
    TabbedContent,
    TabPane,
)

# ─── Helpers ──────────────────────────────────────────────────────────────────

IS_MACOS = platform.system() == "Darwin"
HISTORY_LEN = 60  # data-points kept for sparklines


def fmt_bytes(n: float, suffix: str = "B") -> str:
    for unit in ("", "K", "M", "G", "T"):
        if abs(n) < 1024:
            return f"{n:6.1f} {unit}{suffix}"
        n /= 1024
    return f"{n:.1f} P{suffix}"


def fmt_uptime(td: timedelta) -> str:
    total = int(td.total_seconds())
    d, r = divmod(total, 86400)
    h, r = divmod(r, 3600)
    m, s = divmod(r, 60)
    parts = []
    if d:
        parts.append(f"{d}d")
    if h:
        parts.append(f"{h}h")
    parts.append(f"{m}m {s}s")
    return " ".join(parts)


def usage_color(pct: float) -> str:
    if pct >= 90:
        return "bold red"
    if pct >= 70:
        return "bold yellow"
    return "bold green"


def bar(pct: float, width: int = 20) -> Text:
    filled = int(pct / 100 * width)
    style = usage_color(pct)
    t = Text()
    t.append("[", style="dim")
    t.append("█" * filled, style=style)
    t.append("░" * (width - filled), style="dim")
    t.append("]", style="dim")
    t.append(f" {pct:5.1f}%", style=style)
    return t


# ─── Data collectors ──────────────────────────────────────────────────────────

class ThermalCollector:
    """Reads CPU temperature and fan speeds using multiple methods with caching."""

    _ioreg_cache: Optional[str] = None
    _ioreg_time: float = 0.0
    _IOREG_TTL: float = 4.0

    _pm_cache: Optional[str] = None
    _pm_time: float = 0.0
    _PM_TTL: float = 4.0

    @staticmethod
    def _run(cmd: list[str], timeout: int = 3) -> Optional[str]:
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            return r.stdout if r.returncode == 0 else None
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return None

    @classmethod
    def _ioreg(cls) -> Optional[str]:
        now = time.monotonic()
        if cls._ioreg_cache is not None and now - cls._ioreg_time < cls._IOREG_TTL:
            return cls._ioreg_cache
        out = cls._run(["ioreg", "-r", "-c", "AppleSMC", "-d", "3"], timeout=5)
        cls._ioreg_cache = out
        cls._ioreg_time = now
        return out

    @classmethod
    def _powermetrics(cls) -> Optional[str]:
        now = time.monotonic()
        if cls._pm_cache is not None and now - cls._pm_time < cls._PM_TTL:
            return cls._pm_cache
        # sudo -n = non-interactive; works when app is run with sudo or NOPASSWD is set
        out = cls._run(
            ["sudo", "-n", "powermetrics", "-n", "1", "-i", "500", "--samplers", "smc"],
            timeout=8,
        )
        cls._pm_cache = out
        cls._pm_time = now
        return out

    @staticmethod
    def _sp78(hex_str: str) -> Optional[float]:
        """Decode SP78 fixed-point temperature (2 bytes big-endian, /256 = °C)."""
        try:
            if len(hex_str) < 4:
                return None
            val = int(hex_str[:4], 16) / 256.0
            return val if 1.0 < val < 150.0 else None
        except ValueError:
            return None

    @staticmethod
    def _fpe2(hex_str: str) -> Optional[int]:
        """Decode FPE2 fixed-point fan speed (2 bytes big-endian, >>2 = RPM)."""
        try:
            if len(hex_str) < 4:
                return None
            rpm = int(hex_str[:4], 16) >> 2
            return rpm if 0 < rpm < 12000 else None
        except ValueError:
            return None

    @classmethod
    def _parse_powermetrics(cls, out: str) -> tuple[dict[str, float], dict[str, int]]:
        temps: dict[str, float] = {}
        fans: dict[str, int] = {}
        for m in re.finditer(r'CPU die temperature:\s*([\d.]+)', out):
            temps["CPU Die"] = float(m.group(1))
        for m in re.finditer(r'GPU die temperature:\s*([\d.]+)', out):
            temps["GPU Die"] = float(m.group(1))
        # Generic "X temperature: N C" lines
        for m in re.finditer(r'([\w][\w ]+temperature):\s*([\d.]+)\s*C', out, re.IGNORECASE):
            label = m.group(1).strip().title()
            if label not in {"Cpu Die Temperature", "Gpu Die Temperature"}:
                temps[label] = float(m.group(2))
        for i, m in enumerate(re.finditer(r'Fan \d+[^:]*:\s*(\d+)\s*rpm', out, re.IGNORECASE)):
            fans[f"Fan {i + 1}"] = int(m.group(1))
        if not fans:
            for i, m in enumerate(re.finditer(r'Fan:\s*(\d+)\s*rpm', out, re.IGNORECASE)):
                fans[f"Fan {i + 1}"] = int(m.group(1))
        return temps, fans

    @classmethod
    def get_temperatures(cls) -> dict[str, float]:
        temps: dict[str, float] = {}

        # 1. psutil (Linux / some Intel Macs)
        if hasattr(psutil, "sensors_temperatures"):
            raw = psutil.sensors_temperatures() or {}
            for name, entries in raw.items():
                for i, e in enumerate(entries):
                    label = e.label or f"core{i}"
                    temps[f"{name}/{label}"] = e.current

        if not IS_MACOS:
            return temps

        # 2. powermetrics via sudo -n (works if launched with sudo or NOPASSWD)
        pm = cls._powermetrics()
        if pm:
            pm_temps, _ = cls._parse_powermetrics(pm)
            temps.update(pm_temps)
            if temps:
                return temps

        # 3. osx-cpu-temp (brew install osx-cpu-temp) — Intel only, no sudo needed
        out = cls._run(["osx-cpu-temp", "-c"], timeout=3) or cls._run(["osx-cpu-temp"], timeout=3)
        if out:
            m = re.search(r"([\d.]+)", out)
            if m:
                temps["CPU"] = float(m.group(1))
                return temps

        # 4. iStats Ruby gem (gem install iStats)
        out = cls._run(["istats", "cpu", "--no-graphs"], timeout=4)
        if out:
            m = re.search(r"CPU temp:\s*([\d.]+)", out)
            if m:
                temps["CPU (iStats)"] = float(m.group(1))
                return temps

        # 5. ioreg SMC — values are hex-encoded SP78 fixed-point, NOT plain integers
        #    e.g.  "TC0P" = <3c000000>  →  0x3c00 / 256 = 60.0 °C
        out = cls._ioreg()
        if out:
            for m in re.finditer(r'"TC(\w{2})"\s*=\s*<([0-9a-f]+)>', out):
                val = cls._sp78(m.group(2))
                if val is not None:
                    temps[f"SMC/TC{m.group(1)}"] = val

        return temps

    @classmethod
    def get_fans(cls) -> dict[str, int]:
        fans: dict[str, int] = {}

        # 1. psutil
        if hasattr(psutil, "sensors_fans"):
            raw = psutil.sensors_fans() or {}
            for name, entries in raw.items():
                for i, e in enumerate(entries):
                    fans[f"{name}/{e.label or i}"] = int(e.current)

        if not IS_MACOS:
            return fans

        # 2. powermetrics
        pm = cls._powermetrics()
        if pm:
            _, pm_fans = cls._parse_powermetrics(pm)
            fans.update(pm_fans)
            if fans:
                return fans

        # 3. iStats
        out = cls._run(["istats", "fan", "--no-graphs"], timeout=4)
        if out:
            for i, m in enumerate(re.finditer(r"Fan \d+ speed:\s*(\d+)", out)):
                fans[f"Fan {i + 1} (iStats)"] = int(m.group(1))
            if fans:
                return fans

        # 4. ioreg SMC — fan actual speed keys: "F0Ac" = <09600000>
        #    FPE2 format: raw >> 2 = RPM
        out = cls._ioreg()
        if out:
            for m in re.finditer(r'"F(\d+)Ac"\s*=\s*<([0-9a-f]+)>', out):
                rpm = cls._fpe2(m.group(2))
                if rpm is not None:
                    fans[f"Fan {int(m.group(1)) + 1}"] = rpm

        return fans


class NetworkMonitor:
    def __init__(self) -> None:
        self._prev = psutil.net_io_counters()
        self._prev_time = time.monotonic()

    def sample(self) -> dict:
        now = time.monotonic()
        cur = psutil.net_io_counters()
        dt = now - self._prev_time or 1
        up = (cur.bytes_sent - self._prev.bytes_sent) / dt
        dn = (cur.bytes_recv - self._prev.bytes_recv) / dt
        self._prev, self._prev_time = cur, now
        return {
            "upload_speed": up,
            "download_speed": dn,
            "total_sent": cur.bytes_sent,
            "total_recv": cur.bytes_recv,
            "packets_sent": cur.packets_sent,
            "packets_recv": cur.packets_recv,
        }


class DiskIOMonitor:
    def __init__(self) -> None:
        self._prev = psutil.disk_io_counters()
        self._prev_time = time.monotonic()

    def sample(self) -> dict:
        now = time.monotonic()
        cur = psutil.disk_io_counters()
        if cur is None:
            return {"read_speed": 0, "write_speed": 0}
        dt = now - self._prev_time or 1
        r = (cur.read_bytes - self._prev.read_bytes) / dt
        w = (cur.write_bytes - self._prev.write_bytes) / dt
        self._prev, self._prev_time = cur, now
        return {"read_speed": r, "write_speed": w}


# ─── Widgets ──────────────────────────────────────────────────────────────────

class MetricCard(Static):
    """A bordered card showing a title + rich-text body."""

    DEFAULT_CSS = """
    MetricCard {
        border: round $primary;
        padding: 0 1;
        margin: 0 1 1 0;
        height: auto;
    }
    MetricCard .card-title {
        text-style: bold;
        color: $accent;
    }
    """

    def __init__(self, title: str, **kw) -> None:
        super().__init__(**kw)
        self._title = title

    def compose(self) -> ComposeResult:
        yield Label(self._title, classes="card-title")
        yield Static("", id="body")

    def update_body(self, content) -> None:
        self.query_one("#body", Static).update(content)


class OverviewTab(Static):
    DEFAULT_CSS = """
    OverviewTab { height: auto; }
    #overview-grid { layout: grid; grid-size: 2; grid-gutter: 0; }
    """

    def compose(self) -> ComposeResult:
        yield Label("System Overview", classes="tab-heading")
        with Container(id="overview-grid"):
            yield MetricCard("  CPU", id="ov-cpu")
            yield MetricCard("  Memory", id="ov-mem")
            yield MetricCard("  Disk", id="ov-disk")
            yield MetricCard("  Network", id="ov-net")
            yield MetricCard("  Thermal", id="ov-thermal")
            yield MetricCard("  Battery", id="ov-battery")
        yield Label("", id="ov-sysinfo")


class CPUTab(Static):
    DEFAULT_CSS = """
    CPUTab { height: auto; }
    #cpu-cores { layout: grid; grid-size: 2; grid-gutter: 0; }
    """

    def compose(self) -> ComposeResult:
        yield Label("CPU Details", classes="tab-heading")
        yield Static("", id="cpu-summary")
        yield Label("Per-Core Usage", classes="section-heading")
        yield Container(id="cpu-cores")
        yield Label("Load Average (1m / 5m / 15m)", classes="section-heading")
        yield Static("", id="cpu-load")
        yield Label("Usage History (60 samples)", classes="section-heading")
        yield Sparkline([], id="cpu-spark", summary_function=max)


class MemoryTab(Static):
    def compose(self) -> ComposeResult:
        yield Label("Memory Details", classes="tab-heading")
        yield Static("", id="mem-summary")
        yield Label("Swap", classes="section-heading")
        yield Static("", id="swap-summary")
        yield Label("RAM Usage History (60 samples)", classes="section-heading")
        yield Sparkline([], id="mem-spark", summary_function=max)


class DiskTab(Static):
    def compose(self) -> ComposeResult:
        yield Label("Disk Usage", classes="tab-heading")
        yield DataTable(id="disk-table")
        yield Label("I/O Speed", classes="section-heading")
        yield Static("", id="disk-io")


class NetworkTab(Static):
    def compose(self) -> ComposeResult:
        yield Label("Network", classes="tab-heading")
        yield Static("", id="net-summary")
        yield Label("Upload History  (60 samples)", classes="section-heading")
        yield Sparkline([], id="net-up-spark", summary_function=max)
        yield Label("Download History (60 samples)", classes="section-heading")
        yield Sparkline([], id="net-dn-spark", summary_function=max)
        yield Label("Interfaces", classes="section-heading")
        yield DataTable(id="iface-table")


class ThermalTab(Static):
    def compose(self) -> ComposeResult:
        yield Label("Thermal & Fans", classes="tab-heading")
        yield Static(
            "[dim]No data? Try one of these (best → fallback):\n"
            "  [bold]sudo python3 macos_monitor.py[/bold]            — works on ALL Macs (uses powermetrics)\n"
            "  [bold]brew install osx-cpu-temp[/bold]                — Intel Macs, no sudo needed\n"
            "  [bold]sudo gem install iStats && istats[/bold]        — Intel Macs, no sudo at runtime[/dim]\n",
            id="thermal-note",
        )
        yield Label("Temperatures", classes="section-heading")
        yield DataTable(id="temp-table")
        yield Label("Fan Speeds", classes="section-heading")
        yield DataTable(id="fan-table")
        yield Label("CPU Temperature History (60 samples)", classes="section-heading")
        yield Sparkline([], id="temp-spark", summary_function=max)


class ProcessTab(Static):
    DEFAULT_CSS = """
    ProcessTab { height: auto; }
    """

    def compose(self) -> ComposeResult:
        yield Label("Top Processes", classes="tab-heading")
        yield DataTable(id="proc-table")


class BatteryTab(Static):
    def compose(self) -> ComposeResult:
        yield Label("Battery", classes="tab-heading")
        yield Static("", id="batt-summary")
        yield Label("Battery Level History (60 samples)", classes="section-heading")
        yield Sparkline([], id="batt-spark", summary_function=max)


# ─── Main App ─────────────────────────────────────────────────────────────────

class MacOSMonitor(App):
    """macOS System Monitor Toolkit"""

    CSS = """
    Screen { background: $surface; }

    .tab-heading {
        text-style: bold underline;
        color: $accent;
        margin: 0 0 1 0;
    }
    .section-heading {
        text-style: bold;
        color: $text-muted;
        margin: 1 0 0 0;
    }

    TabbedContent { height: 1fr; }
    TabPane { padding: 1 2; overflow-y: auto; }

    Sparkline { height: 8; margin: 0 0 1 0; }
    DataTable { height: auto; max-height: 20; }

    MetricCard { min-width: 30; }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("p", "toggle_pause", "Pause/Resume"),
        Binding("r", "set_refresh('1')", "1s refresh"),
        Binding("t", "set_refresh('2')", "2s refresh"),
        Binding("y", "set_refresh('5')", "5s refresh"),
        Binding("plus,=", "increase_refresh", "Slower"),
        Binding("minus", "decrease_refresh", "Faster"),
    ]

    refresh_interval: reactive[float] = reactive(2.0)
    paused: reactive[bool] = reactive(False)

    def __init__(self) -> None:
        super().__init__()
        self._net = NetworkMonitor()
        self._diskio = DiskIOMonitor()
        self._timer: Optional[Timer] = None

        self._cpu_history: deque[float] = deque([0.0] * HISTORY_LEN, maxlen=HISTORY_LEN)
        self._mem_history: deque[float] = deque([0.0] * HISTORY_LEN, maxlen=HISTORY_LEN)
        self._up_history: deque[float] = deque([0.0] * HISTORY_LEN, maxlen=HISTORY_LEN)
        self._dn_history: deque[float] = deque([0.0] * HISTORY_LEN, maxlen=HISTORY_LEN)
        self._temp_history: deque[float] = deque([0.0] * HISTORY_LEN, maxlen=HISTORY_LEN)
        self._batt_history: deque[float] = deque([0.0] * HISTORY_LEN, maxlen=HISTORY_LEN)

        self._disk_table_ready = False
        self._iface_table_ready = False
        self._temp_table_ready = False
        self._fan_table_ready = False
        self._proc_table_ready = False

    # ── Layout ────────────────────────────────────────────────────────────────

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        with TabbedContent(
            "Overview", "CPU", "Memory", "Disk", "Network", "Thermal", "Processes", "Battery"
        ):
            with TabPane("Overview", id="tab-overview"):
                yield OverviewTab()
            with TabPane("CPU", id="tab-cpu"):
                with ScrollableContainer():
                    yield CPUTab()
            with TabPane("Memory", id="tab-memory"):
                with ScrollableContainer():
                    yield MemoryTab()
            with TabPane("Disk", id="tab-disk"):
                with ScrollableContainer():
                    yield DiskTab()
            with TabPane("Network", id="tab-network"):
                with ScrollableContainer():
                    yield NetworkTab()
            with TabPane("Thermal", id="tab-thermal"):
                with ScrollableContainer():
                    yield ThermalTab()
            with TabPane("Processes", id="tab-processes"):
                with ScrollableContainer():
                    yield ProcessTab()
            with TabPane("Battery", id="tab-battery"):
                with ScrollableContainer():
                    yield BatteryTab()
        yield Footer()

    def on_mount(self) -> None:
        self.title = "macOS System Monitor"
        self.sub_title = f"Refreshing every {self.refresh_interval:.0f}s  |  q=quit  p=pause"
        self._setup_tables()
        self._collect_and_update()
        self._timer = self.set_interval(self.refresh_interval, self._collect_and_update)

    # ── Table setup ───────────────────────────────────────────────────────────

    def _setup_tables(self) -> None:
        dt: DataTable = self.query_one("#disk-table", DataTable)
        dt.add_columns("Mount", "Device", "FS", "Total", "Used", "Free", "Usage")
        self._disk_table_ready = True

        it: DataTable = self.query_one("#iface-table", DataTable)
        it.add_columns("Interface", "IP", "Sent", "Recv", "Speed↑", "Speed↓")
        self._iface_table_ready = True

        tt: DataTable = self.query_one("#temp-table", DataTable)
        tt.add_columns("Sensor", "Temperature")
        self._temp_table_ready = True

        ft: DataTable = self.query_one("#fan-table", DataTable)
        ft.add_columns("Fan", "Speed (RPM)")
        self._fan_table_ready = True

        pt: DataTable = self.query_one("#proc-table", DataTable)
        pt.add_columns("PID", "Name", "CPU %", "Mem %", "Status")
        self._proc_table_ready = True

    # ── Data collection ───────────────────────────────────────────────────────

    def _collect_and_update(self) -> None:
        if self.paused:
            return
        try:
            cpu_pct = psutil.cpu_percent(interval=None)
            cpu_per = psutil.cpu_percent(interval=None, percpu=True)
            cpu_freq = psutil.cpu_freq()
            load = psutil.getloadavg()
            mem = psutil.virtual_memory()
            swap = psutil.swap_memory()
            net = self._net.sample()
            diskio = self._diskio.sample()
            battery = psutil.sensors_battery()
            temps = ThermalCollector.get_temperatures()
            fans = ThermalCollector.get_fans()

            self._cpu_history.append(cpu_pct)
            self._mem_history.append(mem.percent)
            self._up_history.append(net["upload_speed"])
            self._dn_history.append(net["download_speed"])
            if temps:
                self._temp_history.append(next(iter(temps.values())))
            if battery:
                self._batt_history.append(battery.percent)

            self._update_overview(cpu_pct, mem, net, diskio, temps, fans, battery)
            self._update_cpu(cpu_pct, cpu_per, cpu_freq, load)
            self._update_memory(mem, swap)
            self._update_disk(diskio)
            self._update_network(net)
            self._update_thermal(temps, fans)
            self._update_processes()
            self._update_battery(battery)
            self._update_sysinfo()

        except Exception as exc:
            self.sub_title = f"Error: {exc}"

    # ── Update helpers ────────────────────────────────────────────────────────

    def _update_overview(self, cpu_pct, mem, net, diskio, temps, fans, battery) -> None:
        # CPU
        t = Text()
        t.append_text(bar(cpu_pct))
        freq = psutil.cpu_freq()
        if freq:
            t.append(f"\n  {freq.current:.0f} MHz  (max {freq.max:.0f} MHz)")
        t.append(f"\n  {psutil.cpu_count(logical=False)} cores / {psutil.cpu_count()} threads")
        self.query_one("#ov-cpu", MetricCard).update_body(t)

        # Memory
        t = Text()
        t.append_text(bar(mem.percent))
        t.append(f"\n  {fmt_bytes(mem.used)} / {fmt_bytes(mem.total)}")
        t.append(f"\n  Available: {fmt_bytes(mem.available)}")
        self.query_one("#ov-mem", MetricCard).update_body(t)

        # Disk
        try:
            root = psutil.disk_usage("/")
            t = Text()
            t.append_text(bar(root.percent))
            t.append(f"\n  {fmt_bytes(root.used)} / {fmt_bytes(root.total)}")
            t.append(f"\n  R: {fmt_bytes(diskio['read_speed'])}/s  W: {fmt_bytes(diskio['write_speed'])}/s")
        except Exception:
            t = Text("unavailable")
        self.query_one("#ov-disk", MetricCard).update_body(t)

        # Network
        t = Text()
        t.append(f"  ↑ {fmt_bytes(net['upload_speed'])}/s\n", style="green")
        t.append(f"  ↓ {fmt_bytes(net['download_speed'])}/s\n", style="cyan")
        t.append(f"  Total sent: {fmt_bytes(net['total_sent'])}\n", style="dim")
        t.append(f"  Total recv: {fmt_bytes(net['total_recv'])}", style="dim")
        self.query_one("#ov-net", MetricCard).update_body(t)

        # Thermal
        t = Text()
        if temps:
            for k, v in list(temps.items())[:3]:
                color = "red" if v > 90 else "yellow" if v > 75 else "green"
                t.append(f"  {k.split('/')[-1]}: ", style="dim")
                t.append(f"{v:.1f}°C\n", style=f"bold {color}")
        else:
            t.append("  No sensor data available\n", style="dim")
        if fans:
            for k, v in list(fans.items())[:2]:
                t.append(f"  {k}: ", style="dim")
                t.append(f"{v} RPM\n", style="bold cyan")
        else:
            t.append("  No fan data available", style="dim")
        self.query_one("#ov-thermal", MetricCard).update_body(t)

        # Battery
        t = Text()
        if battery:
            t.append_text(bar(battery.percent))
            status = "Charging" if battery.power_plugged else "Discharging"
            icon = "" if battery.power_plugged else ""
            t.append(f"\n  {icon} {status}")
            if battery.secsleft > 0 and not battery.power_plugged:
                secs = battery.secsleft
                t.append(f"  ({secs//3600}h {(secs%3600)//60}m left)")
        else:
            t.append("  No battery / Desktop Mac", style="dim")
        self.query_one("#ov-battery", MetricCard).update_body(t)

    def _update_cpu(self, cpu_pct, cpu_per, cpu_freq, load) -> None:
        freq_str = f"{cpu_freq.current:.0f} MHz (max {cpu_freq.max:.0f} MHz)" if cpu_freq else "N/A"
        t = Text()
        t.append(f"  Total: ")
        t.append_text(bar(cpu_pct))
        t.append(f"\n  Frequency: {freq_str}")
        t.append(f"\n  Physical cores: {psutil.cpu_count(logical=False)}, Logical: {psutil.cpu_count()}")
        self.query_one("#cpu-summary", Static).update(t)

        # Per-core bars
        container = self.query_one("#cpu-cores", Container)
        container.remove_children()
        for i, pct in enumerate(cpu_per):
            lbl = Static(Text.assemble(f"  Core {i:2d} ", bar(pct, width=14)))
            container.mount(lbl)

        # Load
        t = Text()
        t.append(f"  {load[0]:.2f}  /  {load[1]:.2f}  /  {load[2]:.2f}")
        self.query_one("#cpu-load", Static).update(t)

        spark = self.query_one("#cpu-spark", Sparkline)
        spark.data = list(self._cpu_history)

    def _update_memory(self, mem, swap) -> None:
        t = Text()
        t.append("  RAM   ")
        t.append_text(bar(mem.percent))
        t.append(f"\n  Used:      {fmt_bytes(mem.used)}")
        t.append(f"\n  Available: {fmt_bytes(mem.available)}")
        t.append(f"\n  Total:     {fmt_bytes(mem.total)}")
        if hasattr(mem, "cached"):
            t.append(f"\n  Cached:    {fmt_bytes(mem.cached)}")
        self.query_one("#mem-summary", Static).update(t)

        t = Text()
        t.append("  Swap  ")
        t.append_text(bar(swap.percent))
        t.append(f"\n  Used:  {fmt_bytes(swap.used)}")
        t.append(f"\n  Total: {fmt_bytes(swap.total)}")
        self.query_one("#swap-summary", Static).update(t)

        spark = self.query_one("#mem-spark", Sparkline)
        spark.data = list(self._mem_history)

    def _update_disk(self, diskio) -> None:
        dt = self.query_one("#disk-table", DataTable)
        dt.clear()
        for p in psutil.disk_partitions():
            try:
                u = psutil.disk_usage(p.mountpoint)
                color = usage_color(u.percent)
                dt.add_row(
                    p.mountpoint,
                    p.device.replace("/dev/", ""),
                    p.fstype,
                    fmt_bytes(u.total),
                    fmt_bytes(u.used),
                    fmt_bytes(u.free),
                    Text(f"{u.percent:5.1f}%", style=color),
                )
            except PermissionError:
                continue

        t = Text()
        t.append(f"  Read:  {fmt_bytes(diskio['read_speed'])}/s\n", style="green")
        t.append(f"  Write: {fmt_bytes(diskio['write_speed'])}/s", style="yellow")
        self.query_one("#disk-io", Static).update(t)

    def _update_network(self, net) -> None:
        t = Text()
        t.append(f"  Upload:   {fmt_bytes(net['upload_speed'])}/s\n", style="bold green")
        t.append(f"  Download: {fmt_bytes(net['download_speed'])}/s\n", style="bold cyan")
        t.append(f"\n  Total Sent: {fmt_bytes(net['total_sent'])}\n", style="dim")
        t.append(f"  Total Recv: {fmt_bytes(net['total_recv'])}\n", style="dim")
        t.append(f"  Packets ↑: {net['packets_sent']:,}  ↓: {net['packets_recv']:,}", style="dim")
        self.query_one("#net-summary", Static).update(t)

        self.query_one("#net-up-spark", Sparkline).data = list(self._up_history)
        self.query_one("#net-dn-spark", Sparkline).data = list(self._dn_history)

        # Interfaces
        it = self.query_one("#iface-table", DataTable)
        it.clear()
        addrs = psutil.net_if_addrs()
        stats = psutil.net_if_stats()
        iface_io = psutil.net_io_counters(pernic=True)
        for iface, st in stats.items():
            if not st.isup:
                continue
            ip = next(
                (a.address for a in addrs.get(iface, []) if a.family.name == "AF_INET"),
                "—",
            )
            io = iface_io.get(iface)
            sent = fmt_bytes(io.bytes_sent) if io else "—"
            recv = fmt_bytes(io.bytes_recv) if io else "—"
            speed = f"{st.speed} Mbps" if st.speed else "—"
            it.add_row(iface, ip, sent, recv, speed, "—")

    def _update_thermal(self, temps, fans) -> None:
        tt = self.query_one("#temp-table", DataTable)
        tt.clear()
        if temps:
            for name, val in temps.items():
                color = "red" if val > 90 else "yellow" if val > 75 else "green"
                tt.add_row(name, Text(f"{val:.1f} °C", style=f"bold {color}"))
        else:
            tt.add_row(
                Text("No sensor data", style="bold yellow"),
                Text("See install options above ↑", style="dim"),
            )

        ft = self.query_one("#fan-table", DataTable)
        ft.clear()
        if fans:
            for name, rpm in fans.items():
                color = "red" if rpm > 4500 else "yellow" if rpm > 2800 else "green"
                ft.add_row(name, Text(f"{rpm:,} RPM", style=f"bold {color}"))
        else:
            ft.add_row(
                Text("No fan data", style="bold yellow"),
                Text("Run with sudo to enable fan readings", style="dim"),
            )

        if self._temp_history and any(v > 0 for v in self._temp_history):
            self.query_one("#temp-spark", Sparkline).data = list(self._temp_history)

    def _update_processes(self) -> None:
        pt = self.query_one("#proc-table", DataTable)
        pt.clear()
        procs = []
        for p in psutil.process_iter(["pid", "name", "cpu_percent", "memory_percent", "status"]):
            try:
                procs.append(p.info)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        procs.sort(key=lambda x: x.get("cpu_percent") or 0, reverse=True)
        for info in procs[:20]:
            cpu = info.get("cpu_percent") or 0.0
            mem = info.get("memory_percent") or 0.0
            cpu_color = usage_color(cpu)
            pt.add_row(
                str(info["pid"]),
                (info.get("name") or "?")[:28],
                Text(f"{cpu:5.1f}%", style=cpu_color),
                Text(f"{mem:5.1f}%"),
                info.get("status", "?"),
            )

    def _update_battery(self, battery) -> None:
        t = Text()
        if battery:
            pct = battery.percent
            t.append("  Level   ")
            t.append_text(bar(pct, width=30))
            if battery.power_plugged:
                t.append("\n  Status:  Charging / Plugged In", style="bold green")
            else:
                t.append("\n  Status:  On Battery", style="bold yellow")
            if battery.secsleft > 0 and not battery.power_plugged:
                secs = battery.secsleft
                t.append(f"\n  Time remaining: {secs//3600}h {(secs%3600)//60}m")
            elif battery.power_plugged and battery.percent < 100:
                t.append("\n  Charging…")
            elif battery.percent >= 100:
                t.append("\n  Fully charged")

            # macOS battery health via ioreg
            if IS_MACOS:
                try:
                    out = subprocess.run(
                        ["ioreg", "-r", "-c", "AppleSmartBattery", "-d", "1"],
                        capture_output=True, text=True, timeout=3,
                    ).stdout
                    cap = re.search(r'"MaxCapacity"\s*=\s*(\d+)', out)
                    design = re.search(r'"DesignCapacity"\s*=\s*(\d+)', out)
                    cycle = re.search(r'"CycleCount"\s*=\s*(\d+)', out)
                    if cap and design:
                        health = int(cap.group(1)) / int(design.group(1)) * 100
                        t.append(f"\n  Health: {health:.1f}%")
                    if cycle:
                        t.append(f"\n  Cycle count: {cycle.group(1)}")
                except Exception:
                    pass
        else:
            t.append("\n  No battery detected (Desktop or unsupported).", style="dim")
        self.query_one("#batt-summary", Static).update(t)

        if self._batt_history and any(v > 0 for v in self._batt_history):
            self.query_one("#batt-spark", Sparkline).data = list(self._batt_history)

    def _update_sysinfo(self) -> None:
        boot = datetime.fromtimestamp(psutil.boot_time())
        uptime = datetime.now() - boot
        ver = platform.mac_ver()[0] if IS_MACOS else platform.version()
        proc = platform.processor() or platform.machine()
        t = Text()
        t.append("\n  System: ", style="dim")
        t.append(f"{platform.system()} {ver}  |  ", style="bold")
        t.append("Host: ", style="dim")
        t.append(f"{platform.node()}  |  ", style="bold")
        t.append("Processor: ", style="dim")
        t.append(f"{proc}  |  ", style="bold")
        t.append("Uptime: ", style="dim")
        t.append(fmt_uptime(uptime), style="bold cyan")
        self.query_one("#ov-sysinfo", Label).update(t)

    # ── Actions ───────────────────────────────────────────────────────────────

    def action_toggle_pause(self) -> None:
        self.paused = not self.paused
        state = "PAUSED" if self.paused else f"every {self.refresh_interval:.0f}s"
        self.sub_title = f"Refresh: {state}  |  q=quit  p=pause/resume"

    def action_set_refresh(self, secs: str) -> None:
        self.refresh_interval = float(secs)
        self._restart_timer()

    def action_increase_refresh(self) -> None:
        self.refresh_interval = min(30.0, self.refresh_interval + 1.0)
        self._restart_timer()

    def action_decrease_refresh(self) -> None:
        self.refresh_interval = max(1.0, self.refresh_interval - 1.0)
        self._restart_timer()

    def _restart_timer(self) -> None:
        if self._timer:
            self._timer.stop()
        self._timer = self.set_interval(self.refresh_interval, self._collect_and_update)
        self.sub_title = f"Refreshing every {self.refresh_interval:.0f}s  |  q=quit  p=pause"


# ─── Entry point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys

    if "--help" in sys.argv or "-h" in sys.argv:
        print(
            "macOS System Monitor\n\n"
            "Usage: python macos_monitor.py\n\n"
            "Keyboard shortcuts:\n"
            "  q         Quit\n"
            "  p         Pause / Resume updates\n"
            "  r         Refresh every 1 second\n"
            "  t         Refresh every 2 seconds (default)\n"
            "  y         Refresh every 5 seconds\n"
            "  + / =     Increase interval by 1s\n"
            "  -         Decrease interval by 1s\n\n"
            "Temperature / fan support:\n"
            "  - Install osx-cpu-temp: brew install osx-cpu-temp\n"
            "  - For full data on Apple Silicon: sudo python macos_monitor.py\n"
        )
        sys.exit(0)

    MacOSMonitor().run()
