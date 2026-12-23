"""Input arbitration. No characters, key codes or pointer positions are persisted."""
from time import monotonic


class Intent:
    def __init__(self):
        self.anchor = None
        self.esc_down = False
        self.last_esc = float("-inf")
        self.pending = ""
        self.own_events = 0
        self.jitter = 0

    def note(self, reason):
        if not self.pending or reason == "double_escape":
            self.pending = reason

    def mouse(self, point, *, move, own):
        if own:
            self.own_events += 1
            self.anchor = point
        elif not move:
            self.note("pointer_button_or_wheel")
        elif self.anchor is None:
            self.anchor = point
        elif max(abs(a-b) for a, b in zip(point, self.anchor)) >= 5:
            self.anchor = point
            self.note("pointer_move")
        else:
            self.jitter += 1

    def keyboard(self, *, escape, down, own):
        if own:
            self.own_events += 1
            return
        if not escape:
            if down:
                self.note("keyboard")
            return
        if down and not self.esc_down:
            now = monotonic()
            self.note("double_escape" if now-self.last_esc <= .55 else "escape")
            self.last_esc = now
        self.esc_down = down

    def poll(self):
        result, self.pending = self.pending, ""
        return result
