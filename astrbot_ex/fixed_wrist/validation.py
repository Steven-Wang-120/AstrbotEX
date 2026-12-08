"""Small strict validators shared by the hardware-free core."""

import numpy as np
from math import isfinite
from numbers import Real


def finite(value, name="value"):
    if isinstance(value, bool) or not isinstance(value, Real) or not isfinite(value):
        raise ValueError(f"{name} must be a finite real number")
    return float(value)


def bounded(value, lower, upper, name="value"):
    value = finite(value, name)
    if not lower <= value <= upper:
        raise ValueError(f"{name} {value} outside [{lower}, {upper}]")
    return value


def integer(value, lower, upper, name="value"):
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not lower <= value <= upper
    ):
        raise ValueError(f"{name} must be an integer in [{lower}, {upper}]")
    return value


def vector(values, size, name="vector"):
    try:
        values = tuple(values)
    except TypeError as exc:
        raise ValueError(f"{name} must contain {size} numbers") from exc
    if len(values) != size:
        raise ValueError(f"{name} must contain {size} numbers")
    return tuple(finite(v, f"{name}[{i}]") for i, v in enumerate(values))


def matrix(value):
    m = np.asarray(value, dtype=float)
    if (
        m.shape != (4, 4)
        or not np.isfinite(m).all()
        or not np.allclose(m[3], [0, 0, 0, 1])
        or not np.allclose(m[:3, :3].T @ m[:3, :3], np.eye(3), atol=1e-5)
        or not np.isclose(np.linalg.det(m[:3, :3]), 1)
    ):
        raise ValueError("invalid_rigid_transform")
    return m
