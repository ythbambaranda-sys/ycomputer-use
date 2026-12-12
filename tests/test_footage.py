"""Finding the video on the screen, its exact frame, its cuts and fades, and the pictures that tell the story."""

import numpy as np
import pytest
from made_up import PAGE, SCREEN, VIDEO, Player, editor, in_video, page, timeline
from PIL import Image

from ycomputer_use import capture, footage

CELL = footage.reduction(SCREEN[0]) * footage.CELL


def find(p: Player, since: float = 0.0):
    """(what moves, the frame of the video) as the watcher finds them."""
    t, change, _ = p.looks
    on = t >= since
    found = footage.moving_areas(t[on], change[on])
    if not found:
        return None, None
    some = [im for when, im in p.kept if when >= max(since, p.now - 4)]
    some = [some[i] for i in np.unique(np.linspace(0, len(some) - 1, 4).round().astype(int))]
    pictures = [np.asarray(im.convert("L")) for im in some]
    pixels = [tuple(v * CELL for v in m.box) for m in found]
    frames = [footage.find_frame(pictures, box, [tuple(v * CELL for v in b) for b in m.outline], CELL * 3 // 2)
              for m, box in zip(found, pixels)]
    best = footage.best_frame(pixels, frames)
    return found[max(0, best)], frames[best] if best >= 0 else None


def off(box, want=VIDEO) -> int:
    return max(abs(a - b) for a, b in zip(box, want))


# --------------------------------------------------------------------------- edits


def test_hard_cuts_are_timed_to_the_frame():
    p = Player()
    begins = [p.play(s, seed) for seed, s in enumerate((1.0, 0.5, 0.5, 0.2, 0.8, 1.5))]
    edits = footage.find_edits(*in_video(*p.looks))
    assert [e.kind for e in edits] == ["cut"] * 5
    for e, begin in zip(edits, begins[1:]):
        assert abs(e.at - (begin - 0.5 / 30)) < 0.02


def test_no_cut_where_the_camera_only_moves_fast():
    p = Player()
    p.play(1.0, 1, speed=30)
    p.play(1.5, 1, speed=600)
    p.play(1.0, 1, speed=30)
    assert [e for e in footage.find_edits(*in_video(*p.looks)) if e.start > 1.1 and e.end < 2.4] == []


def test_a_flash_is_an_effect_and_not_a_cut():
    p = Player()
    p.play(1.0, 1)
    p.play(0.07, 1, blend=lambda u: ("white", 0.85))
    p.play(1.0, 1)
    edits = footage.find_edits(*in_video(*p.looks))
    assert [e.kind for e in edits] == ["flash"]
    shots = footage.find_shots(0.0, p.now, edits, *in_video(*p.looks)[:2])
    assert len(shots) == 1


def test_two_quick_cuts_are_not_a_flash():
    """The shots before and after are alike (the same light, other things in it), and the one between them is short and dark."""
    p = Player()
    p.play(1.0, 1, blend=lambda u: ((225, 225, 235), 0.6))
    a = p.play(5 / 30, 2, blend=lambda u: ("black", 0.9))
    b = p.play(1.0, 9, blend=lambda u: ((225, 225, 235), 0.6))
    edits = footage.find_edits(*in_video(*p.looks))
    assert [e.kind for e in edits] == ["cut", "cut"]
    assert abs(edits[0].at - a) < 0.03 and abs(edits[1].at - b) < 0.03


def test_a_flash_in_slow_footage_is_not_a_fade():
    """Fades are looked for in every second look, which may miss the one that is white."""
    for rest in (1.0, 1.0 + 1 / 30):
        p = Player()
        p.play(rest, 1, speed=40)
        p.play(1 / 30, 1, speed=40, blend=lambda u: ("white", 0.85))
        p.play(1.5, 1, speed=40)
        assert [e.kind for e in footage.find_edits(*in_video(*p.looks))] == ["flash"]


def test_a_cut_with_a_white_flash_counts_from_the_flash():
    p = Player()
    p.play(1.0, 1)
    begin = p.play(2 / 30, 2, blend=lambda u: ("white", 0.9))
    p.play(1.0, 2)
    [cut] = footage.find_edits(*in_video(*p.looks))
    assert cut.kind == "cut" and abs(cut.at - (begin - 0.5 / 30)) < 0.02


@pytest.mark.parametrize("buttons", [False, True])
def test_fade_through_black(buttons):
    p = Player()
    p.play(1.2, 1, speed=10, buttons=buttons)
    out = p.play(0.6, 1, speed=10, blend=lambda u: ("black", u), buttons=buttons)
    p.play(0.2, 1, blend=lambda u: ("black", 1.0), buttons=buttons)
    back = p.play(0.6, 2, speed=10, blend=lambda u: ("black", 1 - u), buttons=buttons)
    p.play(1.2, 2, speed=10, buttons=buttons)
    edits = footage.find_edits(*in_video(*p.looks))
    assert [e.name for e in edits] == ["fade through black"]
    assert abs(edits[0].start - out) < 0.12 and abs(edits[0].end - (back + 0.6)) < 0.12


# --------------------------------------------------------------------------- where the video is


def test_finds_the_exact_frame_of_a_video_on_a_page():
    p = Player()
    for seed in range(5):
        p.play(0.8, seed)
    found, frame = find(p)
    assert off([v * CELL for v in found.box]) <= CELL
    assert frame.sure and off(frame.box) <= 1


def test_the_frame_is_complete_even_if_only_a_part_of_the_picture_moves():
    p = Player()
    p.play(3.0, 4, part=(180, 90, 330, 220))  # somebody talks in front of a wall
    found, frame = find(p)
    assert footage.area(found.box) * CELL ** 2 < 0.3 * 480 * 270
    assert off(frame.box) <= 1


def test_scrolling_to_the_video_first_does_not_confuse_it():
    p = Player()
    p.rest(0.3, page())
    for i in range(30):
        p.show(page(scrolled=10 * i))
    for i in range(30):
        p.show(page(scrolled=290 - 10 * i))
    p.rest(0.5, page())
    p.play(2.5, 3)
    _, frame = find(p)
    assert off(frame.box) <= 1


def test_something_changing_below_the_video_does_not_count_as_part_of_it():
    p = Player()
    for seed in range(3):
        p.play(0.7, seed)
    other = page()
    other.paste((200, 40, 40), (100, 340, 580, 420))
    for seed in range(3, 6):
        p.play(0.7, seed, onto=other)
    _, frame = find(p)
    assert off(frame.box) <= 1


def test_full_screen():
    p = Player()
    black = Image.new("RGB", SCREEN)
    for seed in range(4):
        p.play(0.8, seed, onto=black, box=(0, 26, 840, 499))  # 16:9 on a 16:10 screen
    _, frame = find(p)
    assert off(frame.box, (0, 26, 840, 499)) <= 2


def test_a_video_that_has_just_begun_is_found_however_long_it_was_waited_for():
    p = Player()
    p.rest(9.0, page())
    p.play(2.5, 3, speed=20)  # calm, no cut
    p.rest(1.5)
    _, frame = find(p)
    assert off(frame.box) <= 1


def test_finds_the_preview_while_the_editors_timeline_scrolls():
    p = Player()
    for seed in range(4):
        p.play(1.0, seed, onto=editor(), extra=timeline)
    found, frame = find(p)
    assert frame.sure and off(frame.box) <= 1
    assert len(footage.moving_areas(*p.looks[:2])) >= 2  # the timeline moves like a video too


def test_two_clips_stacked_in_a_short_are_one_video():
    """Each clip has a frame of its own, and the one around both lines up with them."""
    lower, both = footage.Frame((300, 290, 540, 425), 1.9, True), footage.Frame((300, 120, 540, 425), 1.3, True)
    moving = [(296, 112, 544, 432), (296, 112, 544, 256), (296, 288, 544, 432)]  # all of it, the upper clip, the lower one
    assert footage.best_frame(moving, [both, None, lower]) == 0
    assert footage.best_frame(moving[2:], [lower]) == 0
    beside = footage.Frame((560, 120, 800, 255), 2.0, True)  # another video next to it is not a part of it
    assert footage.best_frame([moving[1], (556, 112, 804, 260)], [None, beside]) == 1
    page_ = footage.Frame((0, 100, 840, 525), 0.9, True)  # a frame around the preview that doesn't line up with it
    assert footage.best_frame([(96, 56, 584, 336), (0, 380, 840, 480)], [footage.Frame(VIDEO, 1.6, True), page_]) == 0
    assert footage.best_frame([], []) == footage.best_frame([(0, 0, 9, 9)], [None]) == -1


def test_nothing_is_found_on_a_page_that_stands_still():
    p = Player()
    p.rest(2.0, page())
    assert find(p) == (None, None)
    blink = page()
    blink.paste((0, 0, 0), (300, 400, 302, 416))  # a text cursor
    for i in range(6):
        p.rest(0.5, blink if i % 2 else page())
    assert find(p) == (None, None)


def test_the_borders_of_a_frame_show_only_where_they_are():
    p = Player()
    p.play(0.2, 2)
    grey = np.asarray(p.kept[-1][1].convert("L"))
    high, wide = footage.frame_shows(grey, VIDEO)
    assert high > 0.5 and wide > 0.5
    scrolled, _ = footage.frame_shows(grey, (100, 90, 580, 360))
    assert scrolled < 0.4 * high


# --------------------------------------------------------------------------- the storyboard


def test_every_shot_gets_a_picture_and_copies_are_left_out():
    p = Player()
    for seed in range(6):
        p.play(0.5, seed)
    p.rest(4.0)
    t, change, cells = in_video(*p.looks)
    edits = footage.find_edits(t, change, cells)
    shots = footage.find_shots(0.0, p.now, edits, t, change)
    kept = np.array([when for when, _ in p.kept])
    picks = footage.choose(shots, edits, kept, t, cells, 12)
    assert [p_.note for p_ in picks].count("cut") == 5
    assert all(sum(s.start - 0.15 <= kept[p_.index] <= s.end + 0.05 for p_ in picks) >= 1 for s in shots)
    assert len(picks) <= 8  # the last shot stands still for seconds: no need to show that again and again
    few = footage.choose(shots, edits, kept, t, cells, 3)
    assert len(few) == 3


def test_nothing_new_gives_no_picture():
    p = Player()
    p.play(0.3, 1)
    p.rest(2.0)
    t, change, cells = in_video(*p.looks)
    shots = [footage.Shot(1.0, p.now, 0.0, False)]
    kept = np.array([when for when, _ in p.kept] + [1.5])
    assert footage.choose(shots, [], kept, t, cells, 12, shown=cells[-1]) == []


@pytest.mark.parametrize("n,size", [(1, (1920, 1080)), (12, (1920, 1080)), (16, (480, 270)), (5, (400, 900)), (12, (3440, 1440))])
def test_storyboard_fits_what_models_take(n, size):
    board = footage.storyboard([Image.new("RGB", size, PAGE)] * n, ["0:00.0"] * n, [False] * n, capture.font)
    assert max(board.size) <= footage.MAX_SIDE and board.width * board.height <= footage.MAX_PIXELS


def test_storyboard_shows_the_mouse_pointer_where_it_was():
    drawn = []
    footage.storyboard([Image.new("RGB", (1000, 500))] * 2, ["a", "b"], [False] * 2, capture.font, [(500, 250), (-1, 3)],
                       lambda im, x, y: drawn.append((im.size, x, y)))
    [(size, x, y)] = drawn
    assert abs(x - size[0] / 2) <= 1 and abs(y - size[1] / 2) <= 1
