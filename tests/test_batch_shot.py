"""A batch can check its result in just one window: a picture of it (a screenshot step with window=) or just its words
(a read_text step).

A batch's own screenshot is always the whole screen, which costs a model far more to read than the one window it just
worked in. Some apps (Antigravity) also hand tool pictures to their model as a file the model must open, while words come
back in the result itself.
"""

import pytest

from ycomputer_use.engine import Engine, Result
from ycomputer_use.tools import BY_NAME, STEP_ITEMS
from ycomputer_use.windows import ToolFailure

ACTIONS = ("click", "type_text", "press_keys", "scroll", "drag", "move_mouse", "element_action", "window_action",
           "launch", "wait_for", "clipboard_op")


@pytest.fixture
def eng():
    e = Engine.__new__(Engine)
    e.calls = []

    def fake(name):
        def fn(**kw):
            e.calls.append((name, kw))
            return Result(f"{name} done")
        return fn

    for name in ACTIONS:
        setattr(e, name, fake(name))

    def screenshot(**kw):
        e.calls.append(("screenshot", kw))
        what = kw.get("window") or "the whole monitor"
        return Result(f"Picture of {what}\nIn front: x", images=[(f"png of {what}".encode(), "image/png")])

    def read_text(**kw):
        e.calls.append(("read_text", kw))
        return Result('OCR text (1 lines), positions are view coordinates of each line\'s center:\n  "Taps: 1" @10,14')

    e.screenshot, e.read_text = screenshot, read_text
    return e


def test_a_batch_can_end_with_a_picture_of_just_one_window(eng):
    res = eng.batch([{"tool": "click", "element": 3}, {"tool": "screenshot", "window": "Test window"}])
    assert [c[0] for c in eng.calls] == ["click", "screenshot"]
    assert eng.calls[1][1] == {"monitor": 0, "marks": False, "grid": False, "window": "Test window"}
    assert res.images == [(b"png of Test window", "image/png")]
    assert "Step 2 screenshot: Picture of Test window\n  In front: x" in res.text


def test_a_screenshot_step_can_number_the_elements(eng):
    eng.batch([{"tool": "screenshot", "window": "#42", "marks": True}])
    assert eng.calls == [("screenshot", {"monitor": 0, "marks": True, "grid": False, "window": "#42"})]


def test_at_most_three_pictures_per_batch_checked_before_anything_runs(eng):
    steps = [{"tool": "click", "element": 3}] + [{"tool": "screenshot", "window": "A"}] * 4
    with pytest.raises(ToolFailure) as e:
        eng.batch(steps)
    assert "at most 3 screenshot steps" in str(e.value) and str(e.value).endswith("Nothing was run.")
    assert "read_text step" in str(e.value)
    assert eng.calls == []


def test_a_batch_can_end_by_reading_just_the_words_in_one_window(eng):
    res = eng.batch([{"tool": "click", "element": 3}, {"tool": "read_text", "window": "Test window"}])
    assert [c[0] for c in eng.calls] == ["click", "read_text"]
    assert eng.calls[1][1] == {"x": -1, "y": -1, "width": -1, "height": -1, "window": "Test window"}
    assert res.images == []
    assert "Step 2 read_text: OCR text (1 lines)" in res.text and '\n    "Taps: 1" @10,14' in res.text


def test_a_read_text_step_can_read_a_region(eng):
    eng.batch([{"tool": "read_text", "x": 10, "y": 20, "width": 300, "height": 40}])
    assert eng.calls == [("read_text", {"x": 10, "y": 20, "width": 300, "height": 40, "window": ""})]


def test_read_text_steps_do_not_count_as_pictures(eng):
    res = eng.batch([{"tool": "screenshot", "window": "A"}] * 3 + [{"tool": "read_text", "window": "A"}] * 2)
    assert len(res.images) == 3 and [c[0] for c in eng.calls].count("read_text") == 2


def test_the_old_whole_screen_flag_still_works_and_comes_last(eng):
    res = eng.batch([{"tool": "screenshot", "window": "A"}, {"tool": "click", "element": 3}], screenshot=True)
    assert [img for img, _ in res.images] == [b"png of A", b"png of the whole monitor"]


def test_a_batch_without_pictures_returns_none(eng):
    assert eng.batch([{"tool": "click", "element": 3}]).images == []


def test_the_step_schema_offers_the_screenshot_and_read_text_fields():
    props = STEP_ITEMS["properties"]
    assert props["marks"]["type"] == "boolean"
    for tool in ("screenshot", "read_text"):
        assert tool in props["tool"]["description"] and tool in props["window"]["description"]
        assert '{"tool":"%s","window":"<title>"}' % tool in BY_NAME["batch"].description
    assert "read_text" in props["width"]["description"] and "read_text" in props["height"]["description"]
