"""Typing must stop, not spill over, when the window in front or the desktop changes halfway."""

import pytest

from ycomputer_use import inputs, win32
from ycomputer_use.guard import Blocked
from ycomputer_use.inputs import Keyboard


class FakeGuard:
    def __init__(self, fail_after=None):
        self.calls = 0
        self.fail_after = fail_after

    def checkpoint(self, kind="input", progress=""):
        self.calls += 1
        if self.fail_after is not None and self.calls > self.fail_after:
            raise Blocked(f"switched ({progress})", "interrupted")


@pytest.fixture
def sent(monkeypatch):
    """Characters that would have reached the window in front."""
    out = []

    def fake_send(batch):
        for inp in batch:
            if inp.ki.dwFlags & win32.KEYEVENTF_KEYUP:
                continue
            out.append(chr(inp.ki.wScan) if inp.ki.dwFlags & win32.KEYEVENTF_UNICODE else {13: "\n", 9: "\t"}[inp.ki.wVk])
        return len(batch)

    monkeypatch.setattr(inputs, "_send", fake_send)
    monkeypatch.setattr(inputs, "physical_modifiers_down", lambda: [])
    return out


def text(sent):
    return "".join(sent).encode("utf-16", "surrogatepass").decode("utf-16")


def test_types_everything(sent):
    msg = "Hi ünïcödé ✓ 😀\r\nline two\tend"
    n = Keyboard(FakeGuard()).type_text(msg, lambda: True)
    assert text(sent) == msg.replace("\r\n", "\n")
    assert n == len(msg.replace("\r\n", "\n"))


def test_stops_when_another_window_comes_to_the_front(sent):
    with pytest.raises(Blocked) as e:
        Keyboard(FakeGuard()).type_text("x" * 100, lambda: len(sent) < 16)
    assert len(sent) == 16 and "typed 16 of 100" in str(e.value)


def test_stops_when_the_user_switches_desktop(sent):
    with pytest.raises(Blocked):
        Keyboard(FakeGuard(fail_after=3)).type_text("x" * 100, lambda: True)
    assert len(sent) == 3 * 8


def test_nothing_is_typed_if_the_window_is_already_wrong(sent):
    with pytest.raises(Blocked):
        Keyboard(FakeGuard()).type_text("secret", lambda: False)
    assert sent == []
