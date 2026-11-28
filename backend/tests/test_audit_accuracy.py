"""The audit's scoring helpers: the numbers it reports must be the standard ones."""

import importlib.util
import math
import sys
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("audit_accuracy", Path(__file__).resolve().parents[1] / "scripts" / "audit_accuracy.py")
audit = importlib.util.module_from_spec(_spec)
sys.modules["audit_accuracy"] = audit  # dataclasses look their module up here
_spec.loader.exec_module(audit)


def test_log_loss_and_rps_are_the_standard_definitions():
    p = {"H": 0.5, "D": 0.3, "A": 0.2}
    assert audit.log_loss(p, "H") == pytest.approx(-math.log(0.5))
    # RPS for a home win: ((0.5-1)^2 + (0.8-1)^2) / 2
    assert audit.rps(p, "H") == pytest.approx((0.25 + 0.04) / 2)
    assert audit.rps({"H": 1, "D": 0, "A": 0}, "H") == 0


def test_stored_breakdowns_in_both_shapes_are_read():
    assert audit._hda({"home_win": 2, "draw": 1, "away_win": 1}) == {"H": 0.5, "D": 0.25, "A": 0.25}
    assert audit._hda({"H": 0.6, "D": 0.2, "A": 0.2}) == pytest.approx({"H": 0.6, "D": 0.2, "A": 0.2})
    assert audit._hda(None) is None and audit._hda({"home_win": None}) is None


def test_groups():
    assert audit.group_of("UEFA Champions League") == "European cups"
    assert audit.group_of("Spanish La Liga") == "Top five leagues"
    assert audit.group_of("Azerbaijan Premyer Liqa") == "Other domestic leagues"
