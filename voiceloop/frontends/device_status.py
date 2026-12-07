"""Speaker diagnostics for the model: firmware, Wi-Fi, uptime, how well it has been hearing, the music.

Facts only, from what the server already has: the report the speaker sends at every start-up (its config request:
firmware version and build time, Wi-Fi signal, chip), the per-utterance metrics file, and the music player. The model
gets them through one tool and answers only what was asked ("what's the Wi-Fi like?"). No phrase lists (founder's
rule: model first). Nothing here asks the speaker anything live: the Wi-Fi reading is from its last start-up.
"""
import json
import os
import statistics
import threading
import time
from datetime import datetime

from ..base import Skill, Tool
from ..skills._route import decide

UNCLEAR = ("not sure",)  # metrics outcomes: Whisper too unsure, asked to repeat or gave up
NOISE = ("ignored", "wake word only", "follow-up cap", "ignored while answering")


def ago(seconds):
    m = int(seconds // 60)
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h} h {m} min"
    return f"{h // 24} days"


def built(compile_time):
    """'Dec  6 2026T19:58:11Z' (the firmware's __DATE__ T __TIME__) -> '2026-12-06 19:58'."""
    try:
        date, clock = compile_time.rstrip("Z").split("T")
        return datetime.strptime(" ".join(date.split()) + " " + clock, "%b %d %Y %H:%M:%S").strftime("%Y-%m-%d %H:%M")
    except (ValueError, AttributeError):
        return compile_time or "unknown"


def wifi_words(rssi):
    """The firmware's own bands (wifi_board.cc): -60 or better strong, -70 or better medium, else weak."""
    return "strong" if rssi >= -60 else "medium" if rssi >= -70 else "weak"


def boot_line(report):
    """One line for the server log at each start-up."""
    app, board = report.get("application", {}), report.get("board", {})
    rssi = board.get("rssi")
    wifi = f"Wi-Fi {rssi} dBm ({wifi_words(rssi)}), channel {board.get('channel')}" if isinstance(rssi, int) else "Wi-Fi ?"
    return f"firmware {app.get('version', '?')} built {built(app.get('compile_time', ''))}, {wifi}"


class Reports:
    """The last start-up report per speaker, kept on disk so a server restart doesn't lose it (the speaker only
    sends one when it starts)."""

    def __init__(self, path):
        self.path, self.lock, self.data = path, threading.Lock(), {}
        if path and os.path.exists(path):
            try:
                with open(path) as f:
                    self.data = json.load(f)
            except (OSError, ValueError):
                self.data = {}

    def put(self, did, report, at=None):
        with self.lock:
            self.data[did] = {"at": at or time.time(), "report": report}
            if self.path:
                os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
                tmp = self.path + ".tmp"
                with open(tmp, "w") as f:
                    json.dump(self.data, f)
                os.replace(tmp, self.path)

    def get(self, did):
        return self.data.get(did)


def hearing_today(path, did, now=None):
    """Today's utterances for this speaker from the metrics file, as a sentence of facts (or None)."""
    if not path or not os.path.exists(path):
        return None
    day = time.strftime("%Y-%m-%d", time.localtime(now or time.time()))
    rows = []
    with open(path) as f:
        for line in f:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("device") == did and str(r.get("t", "")).startswith(day):
                rows.append(r)
    if not rows:
        return "nothing heard yet today"
    noise = [r for r in rows if r.get("outcome") in NOISE]
    asked = [r for r in rows if r not in noise]
    unclear = [r for r in asked if str(r.get("outcome", "")).startswith(UNCLEAR)]
    levels = [r["level"] for r in asked if r.get("level")]
    floors = [r["noise"] for r in asked if r.get("noise")]
    text = (f"{len(asked)} requests today, {len(unclear)} of them too unclear to act on (asked to repeat or gave up); "
            f"{len(noise)} sounds ignored as noise, other people or a lone wake word")
    if levels and floors:
        text += (f"; typical voice level {statistics.median(levels):.4f} over room noise "
                 f"{statistics.median(floors):.4f} (about {statistics.median(levels) / max(statistics.median(floors), 1e-6):.0f}x)")
    return text


class DeviceStatus(Skill):
    name = "speaker_status"

    def __init__(self, ctx, server):
        super().__init__(ctx)
        self.srv, self.source = server, ""

    def prompt(self):
        """Static (never changes, so the model's prompt cache holds). Live 2026-12-06: with Home Assistant, web search
        and memory tools also offered, the model skipped speaker_status ~2 in 10 and made answers up ("not permitted
        to share diagnostic details", "running since yesterday evening", "firmware up to date")."""
        return ("When you answer through a room speaker, you know nothing about yourself as a device (firmware, "
                "Wi-Fi, signal, uptime, when you rebooted, how well you hear, diagnostics, status) until you call "
                "speaker_status. For any such question, call it first, every time; never answer from memory or "
                "earlier answers.")

    def before_llm(self, turn):
        """The model rarely calls lookup tools by itself (skills/_route.py), and here it skipped speaker_status and
        made answers up (2026-12-06). The shared per-turn router decides; if it is about the speaker, the facts are
        handed over before the model answers."""
        self.source = turn.source
        if not self.source.startswith(self.srv.source_prefix):
            return
        decision = decide(turn)
        if decision and decision.get("needs_device_status"):
            self.ctx.log("[speaker_status (auto)]")
            turn.add_tool_result("speaker_status", {}, self._tool())

    def tools(self):
        if not self.source.startswith(self.srv.source_prefix):
            return []
        return [Tool("speaker_status", "Facts about you, this room speaker: firmware version and build date, Wi-Fi "
                     "signal, uptime (how long since you started or rebooted), how well you have been hearing and "
                     "understanding the user today (counts), and the music. Call it for any question about yourself as "
                     "a device: your connection, firmware, uptime, hearing, a status or diagnostic check. You know none "
                     "of this without calling it.",
                     {"type": "object", "properties": {}}, self._tool, filler=False)]

    def _tool(self, **_):
        return self.facts(self.source[len(self.srv.source_prefix):])

    def facts(self, did, now=None):
        now = now or time.time()
        lines = []
        got = self.srv.reports.get(did)
        if got:
            app, board = got["report"].get("application", {}), got["report"].get("board", {})
            lines.append(f"Firmware: version {app.get('version', 'unknown')}, built {built(app.get('compile_time', ''))}.")
            lines.append(f"Uptime: started {ago(now - got['at'])} ago.")
            rssi = board.get("rssi")
            if isinstance(rssi, int):
                lines.append(f"Wi-Fi at start-up: {rssi} dBm, {wifi_words(rssi)} (-60 or better is strong, below -70 "
                             f"is weak), channel {board.get('channel', '?')}. Not a live reading.")
        else:
            lines.append("No start-up report since this server started keeping them: firmware and Wi-Fi are unknown "
                         "until the speaker is restarted (unplug it and plug it back in).")
        heard = hearing_today(self.srv.s.speaker_metrics_file, did, now)
        if heard:
            lines.append(f"Hearing: {heard}.")
        music = self.srv.music.get(did)
        if music is not None and music.on:
            lines.append(f"Music: {music.now} at {round(music.level * 100)}% level.")
        lines.append("Answer only the part the user asked about, in one or two short spoken sentences. Give the "
                     "numbers; don't grade them (no \"excellent\"). Whether the firmware is the newest is not known: "
                     "never say it is up to date. Say dBm as \"minus 52\", without the unit. Don't read out the "
                     "speaker's address.")
        return " ".join(lines)
