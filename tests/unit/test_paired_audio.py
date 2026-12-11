import csv
import json
import sys
import threading
import types
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "research/bench"))

# Offline tests must import the harness without optional audio packages (CI has no SoundCard or Piper).
soundcard = types.ModuleType("soundcard")
soundcard.default_speaker = lambda: None
soundcard.default_microphone = lambda: None
sys.modules.setdefault("soundcard", soundcard)
piper = types.ModuleType("piper")
piper.PiperVoice = Mock()
sys.modules.setdefault("piper", piper)

import paired_audio as paired


def test_marker_grid_accounts_for_missing_and_duplicate_candidates():
    markers = [{"start_s": x, "end_s": x + 0.2} for x in (1.0, 11.0, 31.0, 31.2, 51.0)]

    result = paired.analyze_markers(markers, expected_period=10.0)

    assert [m["grid_index"] for m in result["markers"]] == [0, 1, 3, 3, 5]
    assert result["missing_count"] == 2
    assert result["duplicate_interval_indices"] == [2]
    assert result["grid_offsets_s"] == [0.0, 0.0, 0.0, 0.2, 0.0]
    assert result["drift_s"] == 0.0


def test_feed_pcm_does_not_call_monitoring_or_save(monkeypatch):
    now = [0.0]

    def clock():
        return now[0]

    player = Mock()
    player.play.side_effect = lambda chunk: now.__setitem__(0, now[0] + len(chunk) / paired.RATE)
    record = {"started_ts": 0.0, "chunks": 0}
    forbidden = Mock(side_effect=AssertionError("monitoring entered the PCM feeder"))
    monkeypatch.setattr(paired, "current_metrics", forbidden)
    monkeypatch.setattr(paired, "save", forbidden)
    monkeypatch.setattr(paired.base, "pactl", forbidden)
    monkeypatch.setattr(paired.base, "q_events", forbidden)

    paired.feed_pcm(
        player,
        np.zeros(paired.FEED_CHUNK * 2, dtype=np.float32),
        record,
        seconds=0.4,
        stop_event=threading.Event(),
        clock=clock,
    )

    assert record["chunks"] == 2
    assert player.play.call_count == 2
    forbidden.assert_not_called()


def test_active_run_save_excludes_completed_runs(tmp_path):
    data = {
        "runs": {
            "none": {"samples": [{"elapsed_s": 1.0, "chunks": 5}]},
            "small": {"samples": [{"elapsed_s": 0.2, "chunks": 1}]},
        },
    }
    path = tmp_path / "active.json"

    paired.save(path, data, only_run="small")

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert list(saved["runs"]) == ["small"]
    with path.with_suffix(".csv").open(encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert [row["variant"] for row in rows] == ["small"]


@pytest.mark.parametrize("pause_s", [0.2, 2.075])
@pytest.mark.parametrize("buffer_s", [0.2, 2.0])
def test_monitor_pause_buffer_exhaustion(pause_s, buffer_s):
    class FakeClock:
        def __init__(self):
            self.now = 0.0

        def __call__(self):
            return self.now

        def advance(self, seconds):
            self.now += seconds

    clock = FakeClock()
    player = Mock(latency=buffer_s)
    pactl = Mock(side_effect=lambda: clock.advance(pause_s * 0.6))
    save = Mock(side_effect=lambda: clock.advance(pause_s * 0.4))

    result = paired.model_monitor_pause(player, pactl, save, clock=clock)

    assert result["pause_s"] == pytest.approx(pause_s)
    assert result["pactl_s"] == pytest.approx(pause_s * 0.6)
    assert result["save_s"] == pytest.approx(pause_s * 0.4)
    expected = buffer_s if pause_s >= buffer_s else None
    assert result["buffer_depleted_after_s"] == expected
    assert result["remaining_buffer_s"] == pytest.approx(max(0.0, buffer_s - pause_s))
    pactl.assert_called_once_with()
    save.assert_called_once_with()


def test_harness_has_no_production_speaker_or_pacat():
    source = Path(paired.__file__).read_text(encoding="utf-8")

    assert "speaker.py" not in source
    assert "pacat" not in source
