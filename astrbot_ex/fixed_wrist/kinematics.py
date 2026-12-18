"""Portable JetMax position kinematics, with explicit model/TCP parameters.

Reference: JetMaxRoboticArm/jetmax_ebap@833d03629040595c43ca7f613bf555062e1be545,
src/kinematic.py. Re-derived signed link vectors replace its unsigned radial
square root. No upstream source is imported. Lengths are metres, angles radians.

Active joints (arm_base, arm_shoulder, arm_elbow) are (legacy alpha1-120deg,
alpha2-90deg, alpha3). Home is (0,0,0), pointing along +X. Shoulder positive
rotates upper link from +Z toward +X; elbow positive rotates forearm downward.
The elbow coordinate is absolute to the level base, not relative to upper arm.
A serial model must compensate shoulder angle before applying the elbow angle.
The tool stays level apart from supported yaw; arbitrary pitch/roll is absent.
"""

from dataclasses import dataclass
import math
from .validation import bounded, vector

JOINT_NAMES = ("arm_base", "arm_shoulder", "arm_elbow")
REFERENCE_COMMIT = "833d03629040595c43ca7f613bf555062e1be545"
REFERENCE_SHA256 = "deb3cb999797de0d822aa43e30b1abde52422308c2471c5b37e140b895606b3e"


class UnreachableError(ValueError):
    pass


@dataclass(frozen=True)
class ArmGeometry:
    base_height: float = 0.0844
    shoulder_radius: float = 0.00814
    upper_arm: float = 0.1284
    forearm: float = 0.138
    tcp_radial: float = 0.0168
    tcp_down: float = 0.0

    def __post_init__(self):
        for name in ("base_height", "shoulder_radius", "tcp_radial", "tcp_down"):
            bounded(getattr(self, name), 0, 10, name)
        for name in ("upper_arm", "forearm"):
            bounded(getattr(self, name), 1e-9, 10, name)


@dataclass(frozen=True)
class ArmLimits:
    # Old source pulse bounds, not a declaration of calibrated hardware safety.
    lower: tuple = tuple(map(math.radians, (-120.0, -48.0, -7.2)))
    upper: tuple = tuple(map(math.radians, (120.0, 120.0, 120.0)))

    def __post_init__(self):
        low, high = vector(self.lower, 3, "lower"), vector(self.upper, 3, "upper")
        if any(a > b for a, b in zip(low, high)):
            raise ValueError("joint lower limit exceeds upper limit")

    def validate(self, joints):
        joints = vector(joints, 3, "joints")
        for name, q, lo, hi in zip(JOINT_NAMES, joints, self.lower, self.upper):
            bounded(q, lo, hi, name)
        return joints


class JetMaxKinematics:
    def __init__(self, geometry=None, limits=None):
        self.geometry = geometry or ArmGeometry()
        self.limits = limits or ArmLimits()

    def forward(self, joints, *, check_limits=True):
        yaw, shoulder, elbow = (
            self.limits.validate(joints)
            if check_limits
            else vector(joints, 3, "joints")
        )
        return self.forward_components(yaw, shoulder, elbow, sin=math.sin, cos=math.cos)

    def forward_components(self, yaw, shoulder, elbow, *, sin, cos):
        """Forward geometry for validated angles, scalar or array-valued."""
        g = self.geometry
        radius = (
            g.shoulder_radius
            + g.upper_arm * sin(shoulder)
            + g.forearm * cos(elbow)
            + g.tcp_radial
        )
        z = (
            g.base_height
            + g.upper_arm * cos(shoulder)
            - g.forearm * sin(elbow)
            - g.tcp_down
        )
        return (radius * cos(yaw), radius * sin(yaw), z)

    def inverse_all(self, position):
        """Return all in-limit branches, rejecting inner/outer unreachable points.

        Only the forward radial working sector is supported. A target on the yaw
        axis has no unique base angle and is rejected. Folded negative-radius
        branches are intentionally excluded from this arm's positioning contract.
        """
        x, y, z = vector(position, 3, "position")
        radial = math.hypot(x, y)
        if radial <= 1e-12:
            raise UnreachableError("base-axis target has an undefined yaw")
        g = self.geometry
        planar_r = radial - g.shoulder_radius - g.tcp_radial
        planar_z = z - g.base_height + g.tcp_down
        distance = math.hypot(planar_r, planar_z)
        minimum, maximum = abs(g.upper_arm - g.forearm), g.upper_arm + g.forearm
        # Tolerance covers floating roundoff only, not a changed workspace bound.
        if distance < minimum - 1e-12 or distance > maximum + 1e-12:
            raise UnreachableError("target outside two-link reach annulus")
        yaw = math.atan2(y, x)
        cosine = (distance**2 - g.upper_arm**2 - g.forearm**2) / (
            2 * g.upper_arm * g.forearm
        )
        cosine = max(-1.0, min(1.0, cosine))
        relative = math.acos(cosine)
        results = []
        for delta in (-relative, relative):
            upper_angle = math.atan2(planar_z, planar_r) - math.atan2(
                g.forearm * math.sin(delta), g.upper_arm + g.forearm * math.cos(delta)
            )
            shoulder = math.pi / 2 - upper_angle
            elbow = -upper_angle - delta
            # Normalization preserves the declared active-joint coordinates.
            shoulder = (shoulder + math.pi) % (2 * math.pi) - math.pi
            elbow = (elbow + math.pi) % (2 * math.pi) - math.pi
            candidate = (yaw, shoulder, elbow)
            # Only remove arithmetic error within 1e-12 at a declared bound.
            candidate = tuple(
                lo if lo - 1e-12 <= q < lo else hi if hi < q <= hi + 1e-12 else q
                for q, lo, hi in zip(candidate, self.limits.lower, self.limits.upper)
            )
            try:
                self.limits.validate(candidate)
            except ValueError:
                continue
            if not any(
                max(abs(a - b) for a, b in zip(candidate, old)) < 1e-10
                for old in results
            ):
                if (
                    max(abs(a - b) for a, b in zip(self.forward(candidate), (x, y, z)))
                    <= 1e-10
                ):
                    results.append(candidate)
        if not results:
            raise UnreachableError(
                "reachable geometry lies outside active-joint limits"
            )
        return tuple(results)

    def inverse(self, position, *, seed=None):
        candidates = self.inverse_all(position)
        if seed is None:
            return candidates[0]
        seed = self.limits.validate(seed)
        return min(candidates, key=lambda q: sum((a - b) ** 2 for a, b in zip(q, seed)))

    @staticmethod
    def to_legacy_angles(joints):
        q1, q2, q3 = vector(joints, 3, "joints")
        return (math.degrees(q1) + 120, math.degrees(q2) + 90, math.degrees(q3))

    @staticmethod
    def from_legacy_angles(angles):
        a1, a2, a3 = vector(angles, 3, "angles")
        return (math.radians(a1 - 120), math.radians(a2 - 90), math.radians(a3))

    @staticmethod
    def joints_to_pulses(joints):
        a1, a2, a3 = JetMaxKinematics.to_legacy_angles(joints)
        return (a1 * 1000 / 240, (210 - a2) * 1000 / 240, (a3 + 120) * 1000 / 240)

    @staticmethod
    def pulses_to_joints(pulses):
        p1, p2, p3 = vector(pulses, 3, "pulses")
        for value in (p1, p2, p3):
            bounded(value, 0, 1000, "pulse")
        return JetMaxKinematics.from_legacy_angles(
            (p1 * 0.24, 210 - p2 * 0.24, p3 * 0.24 - 120)
        )

    @staticmethod
    def to_legacy_position(position):
        x, y, z = vector(position, 3, "position")
        return (1000 * y, -1000 * x, 1000 * z)

    @staticmethod
    def from_legacy_position(position_mm):
        x, y, z = vector(position_mm, 3, "position_mm")
        return (-y / 1000, x / 1000, z / 1000)

    @staticmethod
    def coupled_joints(joints):
        yaw, shoulder, elbow = vector(joints, 3, "joints")
        return {
            "arm_base": yaw,
            "arm_shoulder": shoulder,
            "shoulder_level": -shoulder,
            "arm_elbow": elbow,
            "forearm_level": -elbow,
        }
