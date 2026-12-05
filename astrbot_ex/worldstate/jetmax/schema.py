"""Bounded input parsing. No hardware access and no invented measurements."""
from __future__ import annotations

import json
import math
from collections.abc import Mapping
from types import MappingProxyType

from .camera_sources import CAMERAS, RAW

JOINT_PORTS = {
    'joint_base': 'arm_base', 'joint_shoulder': 'arm_shoulder',
    'joint_elbow': 'arm_elbow', 'joint_gripper': 'gripper',
}
PORTS = (*CAMERAS['camera1'], *JOINT_PORTS, *CAMERAS['camera2'],
         'odom', 'slam_tracking', 'nav2_active', 'clock')
HEALTH_LIMITS_MS = {p: ((150, 300) if p in JOINT_PORTS else
                       (600, 1000) if p in RAW else (800, 1500)) for p in PORTS}
JSON_LIMIT = 65536
JPEG_LIMIT = 512 * 1024
OBJECT_LIMIT = 64


def freeze(value):
    if isinstance(value, Mapping):
        return MappingProxyType({k: freeze(v) for k, v in value.items()})
    if isinstance(value, (tuple, list)):
        return tuple(freeze(v) for v in value)
    return value


def plain(value):
    """Return a detached JSON-compatible view (image bytes are never in snapshots)."""
    if isinstance(value, Mapping):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [plain(v) for v in value]
    return value


def get(obj, key, default=None):
    return obj.get(key, default) if isinstance(obj, Mapping) else getattr(obj, key, default)


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def text(value, name, limit=192, allow_empty=False):
    if not isinstance(value, str) or len(value) > limit or (not value and not allow_empty):
        raise ValueError('invalid_' + name)
    return value


def stamp_ns(value):
    sec, nano = get(value, 'sec'), get(value, 'nanosec')
    if type(sec) is int and type(nano) is int and sec >= 0 and 0 <= nano < 10**9:
        return sec * 10**9 + nano
    return None


def _unique(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError('duplicate_json_key')
        result[k] = v
    return result


def _bad_constant(_):
    raise ValueError('non_finite_json')


def parse_detection(message, camera):
    raw = get(message, 'data')
    if not isinstance(raw, str) or len(raw) > JSON_LIMIT or len(raw.encode('utf-8')) > JSON_LIMIT:
        raise ValueError('invalid_or_oversized_json')
    value = json.loads(raw, object_pairs_hook=_unique, parse_constant=_bad_constant)
    if not isinstance(value, dict):
        raise ValueError('detection_not_object')
    stream = text(value.get('stream_id'), 'stream_id')
    frame = value.get('frame_id')
    if type(frame) is not int or not 0 <= frame <= 2**53 - 1:
        raise ValueError('invalid_frame_id')
    status = text(value.get('status'), 'status', 64)
    epoch = value.get('source_epoch')
    if epoch is not None:
        text(epoch, 'source_epoch')
    result = dict(stream_id=stream, frame_id=f'front-{frame}', source_frame_id=frame,
                  upstream_epoch=epoch, status=status, objects=[], truncated=False,
                  source_timestamp=value.get('timestamp') if finite(value.get('timestamp')) else None,
                  source_stamp=value.get('source_stamp') if finite(value.get('source_stamp')) else None,
                  sensor_timestamp_available=False)
    if status != 'ok':
        # Waiting/error packets need not contain dimensions or a complete frame.
        return result
    width, height = value.get('width'), value.get('height')
    if any(type(x) is not int or not 0 < x <= 65535 for x in (width, height)):
        raise ValueError('invalid_image_dimensions')
    result.update(image_width=width, image_height=height)
    objects = value.get('objects')
    if not isinstance(objects, dict):
        raise ValueError('objects_not_dictionary')
    upstream_truncated = value.get('truncated', False)
    if type(upstream_truncated) is not bool:
        raise ValueError('invalid_detection_truncated_flag')
    result['truncated'] = upstream_truncated or len(objects) > OBJECT_LIMIT
    for index, key in enumerate(sorted(objects)[:OBJECT_LIMIT]):
        text(key, 'source_object_id')
        obj = objects[key]
        if not isinstance(obj, dict) or obj.get('id', key) != key:
            raise ValueError('object_id_mismatch')
        conf = obj.get('conf')
        if not finite(conf) or not 0 <= conf <= 1:
            raise ValueError('invalid_confidence')
        bbox = obj.get('bbox')
        center, pixels = get(bbox, 'c'), get(bbox, 'px')
        if (not isinstance(center, list) or len(center) != 2 or not all(finite(x) for x in center)
                or not isinstance(pixels, list) or len(pixels) != 4 or not all(finite(x) for x in pixels)
                or pixels[0] > pixels[2] or pixels[1] > pixels[3]):
            raise ValueError('invalid_bbox')
        point, depth = camera_point(obj.get('position_3d'), camera)
        result['objects'].append(dict(
            object_id=f'front-{frame}:{index}', source_object_id=key,
            label=text(obj.get('name'), 'label'), color=text(obj.get('color', ''), 'color', allow_empty=True),
            confidence=float(conf), bbox_norm=center, bbox_xyxy=pixels,
            camera_position_m=point, depth_m=depth))
    return result


def camera_point(point, camera):
    # This is a compact camera-frame measurement, never a cross-view transform.
    frame = get(point, 'frame_id')
    valid = get(point, 'valid') is True
    coords = [get(point, k) for k in ('x_m', 'y_m', 'z_m')]
    reason = 'missing_depth_summary'
    if camera == 'camera2':
        reason = 'rgb_only'
    elif point is not None:
        reason = ('out_of_range' if get(point, 'reason') == 'out_of_range' or
                  get(point, 'status') == 'out_of_range' else 'invalid_depth')
        source_ok = get(point, 'status') in (None, 'ok', 'valid', 'measured') and get(point, 'reason') in (None, '')
        if source_ok and valid and isinstance(frame, str) and 0 < len(frame) <= 192 and all(
                finite(v) for v in coords) and coords[-1] > 0:
            return (dict(frame_id=frame, x_m=coords[0], y_m=coords[1], z_m=coords[2],
                         valid=True, reason=None),
                    dict(state='measured', value=coords[2], unit='m'))
    return (dict(frame_id=None, x_m=None, y_m=None, z_m=None, valid=False, reason=reason),
            dict(state='unknown', value=None, unit='m', reason=reason))


def parse_image(message):
    fmt = text(get(message, 'format'), 'image_format', 128)
    fmt_lower = fmt.lower()
    if ('compresseddepth' in fmt_lower or '16uc' in fmt_lower or
            ('jpeg' not in fmt_lower and 'jpg' not in fmt_lower)):
        raise ValueError('unsupported_image_format')
    data = get(message, 'data')
    if data is None or not 4 <= len(data) <= JPEG_LIMIT:
        raise ValueError('invalid_or_oversized_jpeg')
    binary = bytes(data)
    if not binary.startswith(b'\xff\xd8') or not binary.endswith(b'\xff\xd9'):
        raise ValueError('invalid_jpeg_markers')
    header = get(message, 'header')
    name = text(get(header, 'frame_id', ''), 'image_frame', 512, allow_empty=True)
    stream, frame = None, None
    if ':' in name:
        candidate, counter = name.rsplit(':', 1)
        if counter.isascii() and counter.isdigit() and len(counter) <= 16:
            number = int(counter)
            if candidate and len(candidate) <= 192 and number <= 2**53 - 1:
                stream, frame = candidate, f'front-{number}'
    return dict(stream_id=stream, frame_id=frame, header_frame_id=name,
                source_stamp_ns=stamp_ns(get(header, 'stamp')), format=fmt), binary


def parse_joint(message, expected_joint):
    if get(message, 'joint') != expected_joint:
        raise ValueError('joint_topic_identity_mismatch')
    data = {}
    for key in ('joint', 'backend', 'phase', 'goal_id', 'control_enabled', 'motion_configured',
                'feedback_valid', 'position_raw', 'receipt_age_ms', 'query_duration_ms',
                'command_written', 'target_raw', 'target_deg', 'last_written_deg',
                'stop_state', 'error', 'session_id'):
        value = get(message, key)
        if key in ('joint', 'backend', 'phase', 'goal_id', 'stop_state', 'error', 'session_id'):
            value = text(value or '', key, 512, allow_empty=True)
        data[key] = value
    data['session_id'] = data.get('session_id') or None
    errors = [] if data['session_id'] else ['session_id']
    for key in ('tolerance_raw', 'write_started_ns', 'write_finished_ns'):
        value = get(message, key)
        low, high = (-1, 2**31 - 1) if key == 'tolerance_raw' else (0, 2**64 - 1)
        if type(value) is not int or not low <= value <= high:
            errors.append(key)
            value = None
        data[key] = value
    start, end = data['write_started_ns'], data['write_finished_ns']
    if start is not None and end is not None and ((start == 0) != (end == 0) or end < start):
        errors.append('write_interval')
    for key in ('control_enabled', 'motion_configured', 'feedback_valid', 'command_written',
                'measured_angle_valid', 'physical_stop_confirmed', 'sensor_timestamp_available'):
        if type(get(message, key)) is not bool:
            errors.append(key)
    for key in ('position_raw', 'target_raw'):
        value = get(message, key)
        if type(value) is not int or not -(2**31) <= value < 2**31:
            errors.append(key)
    for key in ('receipt_age_ms', 'query_duration_ms', 'target_deg', 'last_written_deg', 'measured_angle_deg'):
        if type(get(message, key)) not in (float, int):
            errors.append(key)
    for key in ('goal_id', 'stop_state', 'error', 'backend', 'phase'):
        if not isinstance(get(message, key), str):
            errors.append(key)
    data['abi_issues'] = errors
    for key in ('received_at', 'published_at'):
        stamp = get(message, key)
        if stamp_ns(stamp) is None:
            errors.append(key)
        data[key] = {'sec': get(stamp, 'sec'), 'nanosec': get(stamp, 'nanosec')}
    # Unknown ROS float fields are retained internally for the shared normalizer.
    # They never reach a JSON snapshot unchanged.
    return data


def parse_auxiliary(source, message):
    if source == 'clock':
        stamp = stamp_ns(get(message, 'clock'))
        if stamp is None:
            raise ValueError('invalid_ros_clock')
        return {'sim_time_ns': stamp}
    if source in ('slam_tracking', 'nav2_active'):
        value = get(message, 'data')
        if type(value) is not bool:
            raise ValueError('invalid_navigation_flag')
        return {'value': value}
    # nav_msgs/Odometry only. The mecanum command/status cache is not odometry.
    header = get(message, 'header')
    pose = get(get(message, 'pose'), 'pose')
    position, orientation = get(pose, 'position'), get(pose, 'orientation')
    fields = {axis: get(position, axis) for axis in ('x', 'y', 'z')}
    rotation = {axis: get(orientation, axis) for axis in ('x', 'y', 'z', 'w')}
    twist = get(get(message, 'twist'), 'twist')
    velocity = {name: get(get(twist, kind), axis) for name, kind, axis in
                [('vx_mps', 'linear', 'x'), ('vy_mps', 'linear', 'y'), ('wz_radps', 'angular', 'z')]}
    if not all(finite(v) for v in (*fields.values(), *rotation.values(), *velocity.values())):
        raise ValueError('invalid_odometry_values')
    if abs(sum(v * v for v in rotation.values()) - 1) > .01:
        raise ValueError('invalid_odometry_quaternion')
    return dict(frame_id=text(get(header, 'frame_id'), 'odom_frame'),
                child_frame_id=text(get(message, 'child_frame_id'), 'odom_child'),
                source_stamp_ns=stamp_ns(get(header, 'stamp')),
                position_m=fields, orientation=rotation, **velocity)
