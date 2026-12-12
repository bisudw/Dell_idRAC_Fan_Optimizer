"""Curve interpolation must match fan-control.sh."""

from fancontrol.config import CurveConfig
from fancontrol.modes.curve import target_for_temp


CURVE = CurveConfig().parsed_points()


def test_curve_below_first_knot():
    assert target_for_temp(40, CURVE) == 18


def test_curve_at_knots():
    assert target_for_temp(45, CURVE) == 18
    assert target_for_temp(55, CURVE) == 22
    assert target_for_temp(65, CURVE) == 26
    assert target_for_temp(70, CURVE) == 36
    assert target_for_temp(74, CURVE) == 48


def test_curve_interpolation_int_division():
    # bash: 18 + 4*5/10 = 20
    assert target_for_temp(50, CURVE) == 20
    # 22 + 4*5/10 = 24
    assert target_for_temp(60, CURVE) == 24
    # 36 + 12*2/4 = 42
    assert target_for_temp(72, CURVE) == 42


def test_curve_above_last_knot():
    assert target_for_temp(80, CURVE) == 48