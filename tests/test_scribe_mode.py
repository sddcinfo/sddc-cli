"""Failure-atomic scribe-mode transaction: rollback after every boundary,
restore-only-what-was-active, journal-first durability. All side effects are
faked, so this exercises ordering + rollback with no GPU/kubectl/systemd.
"""

from __future__ import annotations

import pytest

from sddc.commands.scribe import _txn


class Rec:
    """Records the side-effect call order and lets each op be forced to fail."""

    def __init__(self, *, aidp_active=True, acquire=(True, "scribe"), scale=(True, ""), probe=(True, "ok")):
        self.events: list[str] = []
        self._aidp_active = aidp_active
        self._acquire = acquire
        self._scale = scale
        self._probe = probe

    def ops(self) -> _txn.ModeOps:
        return _txn.ModeOps(
            acquire_lease=lambda: (self.events.append("acquire"), self._acquire)[1],
            release_lease=lambda: self.events.append("release"),
            lease_holder=lambda: "scribe",
            aidp_active=lambda: self._aidp_active,
            aidp_pause=lambda: self.events.append("aidp_pause"),
            aidp_resume=lambda: self.events.append("aidp_resume"),
            scale_scribe=lambda n: (self.events.append(f"scale:{n}"), self._scale)[1],
            scribe_replicas=lambda: {"scribe-asr": 1, "scribe-translate": 1},
            probe_models=lambda: (self.events.append("probe"), self._probe)[1],
            now=lambda: 123.0,
        )


def _journal(tmp_path):
    return _txn.Journal(tmp_path / "txn.json")


def test_on_happy_path_pauses_aidp_and_commits(tmp_path):
    rec = Rec(aidp_active=True)
    j = _journal(tmp_path)
    _txn.turn_on(rec.ops(), j)
    assert rec.events == ["aidp_pause", "acquire", "scale:1", "probe"]
    assert j.read()["phase"] == _txn.PHASE_SCRIBE
    assert j.read()["aidp_was_active"] is True


def test_on_skips_pause_when_aidp_idle(tmp_path):
    rec = Rec(aidp_active=False)
    _txn.turn_on(rec.ops(), _journal(tmp_path))
    assert "aidp_pause" not in rec.events


def test_lease_failure_rolls_back_and_resumes_aidp(tmp_path):
    rec = Rec(aidp_active=True, acquire=(False, "held by aidp"))
    j = _journal(tmp_path)
    with pytest.raises(_txn.ScribeModeError, match="GPU lease"):
        _txn.turn_on(rec.ops(), j)
    assert rec.events == ["aidp_pause", "acquire", "scale:0", "release", "aidp_resume"]
    assert j.read()["phase"] == _txn.PHASE_ROLLED_BACK


def test_scale_failure_rolls_back(tmp_path):
    rec = Rec(aidp_active=True, scale=(False, "no such deploy"))
    with pytest.raises(_txn.ScribeModeError, match="scaling"):
        _txn.turn_on(rec.ops(), _journal(tmp_path))
    assert rec.events == ["aidp_pause", "acquire", "scale:1", "scale:0", "release", "aidp_resume"]


def test_probe_failure_rolls_back(tmp_path):
    rec = Rec(aidp_active=True, probe=(False, "asr HTTP 503"))
    with pytest.raises(_txn.ScribeModeError, match="did not come up"):
        _txn.turn_on(rec.ops(), _journal(tmp_path))
    assert rec.events == ["aidp_pause", "acquire", "scale:1", "probe", "scale:0", "release", "aidp_resume"]


def test_rollback_does_not_resume_aidp_that_was_idle(tmp_path):
    rec = Rec(aidp_active=False, acquire=(False, "x"))
    with pytest.raises(_txn.ScribeModeError):
        _txn.turn_on(rec.ops(), _journal(tmp_path))
    assert "aidp_resume" not in rec.events
    assert rec.events == ["acquire", "scale:0", "release"]


def test_keep_failed_leaves_partial_state(tmp_path):
    rec = Rec(aidp_active=True, probe=(False, "boom"))
    with pytest.raises(_txn.ScribeModeError):
        _txn.turn_on(rec.ops(), _journal(tmp_path), keep_failed=True)
    # no rollback ops after the failing probe
    assert rec.events == ["aidp_pause", "acquire", "scale:1", "probe"]


def test_off_restores_aidp_only_when_it_was_active(tmp_path):
    j = _journal(tmp_path)
    j.write(_txn.PHASE_SCRIBE, aidp_was_active=True, now=1.0)
    rec = Rec()
    _txn.turn_off(rec.ops(), j)
    assert rec.events == ["scale:0", "release", "aidp_resume"]
    assert j.read()["phase"] == _txn.PHASE_OFF


def test_off_leaves_aidp_down_when_it_was_down(tmp_path):
    j = _journal(tmp_path)
    j.write(_txn.PHASE_SCRIBE, aidp_was_active=False, now=1.0)
    rec = Rec()
    _txn.turn_off(rec.ops(), j)
    assert rec.events == ["scale:0", "release"]


def test_ensure_off_is_a_noop(tmp_path):
    j = _journal(tmp_path)
    j.write(_txn.PHASE_OFF, aidp_was_active=False, now=1.0)
    rec = Rec()
    _txn.ensure(rec.ops(), j)
    assert rec.events == []


def test_ensure_defaults_to_scribe_without_journal(tmp_path):
    j = _journal(tmp_path)
    rec = Rec(aidp_active=False)
    _txn.ensure(rec.ops(), j)
    assert "acquire" in rec.events and j.read()["phase"] == _txn.PHASE_SCRIBE


def test_journal_write_is_phase_first_and_preserves_snapshot(tmp_path):
    j = _journal(tmp_path)
    j.write(_txn.PHASE_STARTING, aidp_was_active=True, now=5.0)
    assert j.read() == {"phase": "starting", "aidp_was_active": True, "ts": 5.0}
    j.set_phase(_txn.PHASE_ROLLED_BACK)
    got = j.read()
    assert got["phase"] == "rolled-back" and got["aidp_was_active"] is True and got["ts"] == 5.0


def test_preflight_flags_foreign_holder(tmp_path):
    rec = Rec()
    rec_ops = rec.ops()
    rec_ops.lease_holder = lambda: "aidp"
    rec_ops.probe_models = lambda: (False, "not up")
    notes = _txn.preflight(rec_ops)
    assert any("held by aidp" in n for n in notes)
    assert any("not answering" in n for n in notes)
