"""Measuring what the PC plays: hits, tempo, beats. The sound itself is never kept."""

import numpy as np
from made_up import drums

from ycomputer_use import sound
from ycomputer_use.sound import HOP, RATE, Listener, Meter, summarise


def rows(mono: np.ndarray) -> np.ndarray:
    meter = Meter()
    return np.concatenate([meter.feed(mono[i:i + 1000]) for i in range(0, len(mono), 1000)])


def test_finds_the_beat():
    for bpm in (90, 120, 150):
        heard = summarise(100.0, rows(drums(10, bpm, first=0.2)), 104.0, 109.0)
        assert min(abs(heard.tempo / bpm - k) for k in (0.5, 1, 2)) < 0.02
        true = 100.2 + np.arange(30) * 60 / bpm
        true = true[(true > 104.1) & (true < 108.9)]
        assert all(min(abs(b - h) for h in heard.hits) < 0.02 for b in true)
        assert all(min(abs(b - h) for h in heard.beats) < 0.03 for b in true) or heard.tempo < 0.6 * bpm


def test_noise_and_a_steady_tone_have_no_beat():
    rng = np.random.default_rng(0)
    for mono in (0.1 * rng.standard_normal(8 * RATE), 0.2 * np.sin(2 * np.pi * 300 * np.arange(8 * RATE) / RATE)):
        heard = summarise(0.0, rows(mono.astype(np.float32)), 2.0, 7.0)
        assert heard.tempo is None and len(heard.hits) <= 2 and not heard.silent


def test_silence():
    heard = summarise(0.0, rows(np.zeros(3 * RATE, np.float32)), 0.0, 3.0)
    assert heard.silent and heard.hits == [] and heard.tempo is None
    assert summarise(0.0, np.zeros((0, 9), np.float32), 0.0, 3.0).silent


def test_loudness():
    heard = summarise(0.0, rows((0.5 * np.sin(2 * np.pi * 440 * np.arange(2 * RATE) / RATE)).astype(np.float32)), 0.5, 1.5)
    assert abs(heard.loudest + 6.0) < 0.2


def test_the_listener_fills_gaps_and_forgets():
    ear = Listener()
    loud = np.full(RATE, 0.5, np.float32)
    ear._packet(loud, 10.0)
    ear._packet(loud, 13.0)  # nothing played for two seconds, so Windows sent nothing
    assert ear.sounded and len(ear.loud(10.2, 10.8)) >= 60 and not len(ear.loud(11.3, 12.7)) and len(ear.loud(13.3, 13.7)) >= 40
    assert not len(ear.loud(500, 501))
    start, kept = ear.rows(13.2, 13.4)
    assert abs(start - 13.2) < 0.02 and 20 <= len(kept) <= 22 and kept.shape[1] == 9  # nine numbers per 10 ms, no sound
    for _ in range(3):
        ear._store(np.full(90 * RATE, 0.1, np.float32))
    assert ear.rows(0, 10 ** 6)[1].shape[0] <= Listener.KEEP and not len(ear.loud(10.2, 10.8))
    assert HOP * sound.PER_SECOND == RATE
