"""Metric candidates in native Gemini coordinates. Labels never choose a grasp."""
import base64
import cv2
import numpy as np

from .measure import decode_mask, depth_points, footprint, rays


def foreground(depth, intr, transform, profile, objects):
    """Find additional tabletop components without inventing a category or a depth."""
    mask = np.isfinite(depth) & (depth >= .04) & (depth <= 1.)
    for obj in objects:
        mask &= ~decode_mask(obj, depth.shape)
    # Use a subsampled grid for the otherwise unbounded background.
    v, u = np.nonzero(mask[::2, ::2])
    if len(u) < 12:
        return
    z = depth[2*v, 2*u] - profile["depth_bias_m"]
    points = rays(np.column_stack((2*u, 2*v)), intr) * z[:, None]
    world = points @ transform[:3, :3].T + transform[:3, 3]
    plane, bounds = np.array(profile["table_plane"]), np.array(profile["tcp_box_m"])
    height = world @ plane[:3] + plane[3]
    keep = ((height > 2 * profile["surface_error_m"]) & (height < bounds[2, 1])
            & (world[:, :2] >= bounds[:2, 0]).all(axis=1)
            & (world[:, :2] <= bounds[:2, 1]).all(axis=1))
    grid = np.zeros(mask[::2, ::2].shape, np.uint8)
    grid[v[keep], u[keep]] = 1
    grid = cv2.morphologyEx(grid, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(grid)
    for i in range(1, count):
        x, y, w, h, area = map(int, stats[i])
        if area < 50 or area > .45 * grid.size:
            continue
        pixels = cv2.resize((labels == i).astype(np.uint8), depth.shape[::-1],
                            interpolation=cv2.INTER_NEAREST)
        pixels[~mask] = 0
        encoded = base64.b64encode(cv2.imencode(".png", pixels)[1]).decode()
        yield dict(class_name="unknown", role="target", model="depth", mask_png=encoded,
                   bbox_xyxy=[2*x, 2*y, 2*(x+w), 2*(y+h)])


def geometry(obj, depth, intr, transform, profile):
    xyz, _ = depth_points(obj, depth, intr, transform, profile)
    plane = np.asarray(profile["table_plane"], float)
    normal = plane[:3]
    heights = xyz @ normal + plane[3]
    points = xyz[heights > profile["surface_error_m"]]
    if len(points) < 12:
        raise ValueError("foreground_insufficient")
    top = float(np.quantile(points @ normal + plane[3], .95))
    x = np.cross([0, 1, 0], normal)
    x /= np.linalg.norm(x)
    basis = np.column_stack((x, np.cross(normal, x)))
    # A bounding rectangle is a support envelope, not a semantic shape assumption.
    xy, spans, yaw = footprint(points @ basis, "envelope")
    center = basis @ xy + normal * (top / 2 - plane[3])
    heading = np.arctan2(center[1], center[0])
    pad = profile["pad_axis_tcp"]
    angle = heading + np.arctan2(pad[1], pad[0])
    axis = np.array([np.cos(angle), np.sin(angle), 0.])
    low, high = np.quantile(points @ axis, [.01, .99])
    width = float(high - low)
    if width < .003 or not np.isfinite(width):
        raise ValueError("insufficient_width")
    cam = transform[:3, :3].T @ (center - transform[:3, 3])
    return dict(center_m=center.tolist(), surface_m=np.median(points, axis=0).tolist(),
                height_m=top, sides_m=spans.tolist(), yaw_rad=yaw, support=len(points),
                projected_width_m=width, center_camera_m=cam.tolist(),
                camera_position_m=dict(zip(("x_m", "y_m", "z_m"), cam.tolist()), valid=True))


def measure_scene(frame, detection, depth, transform, profile):
    intr = frame["intrinsics"]
    objects = list(detection["objects"])
    targets = [o for o in objects if o.get("role") != "pad"]
    for i, extra in enumerate(foreground(depth, intr, transform, profile, objects)):
        identity = dict(frame["identity"], object_id=f"depth-{i}")
        targets.append(dict(extra, target_ref=identity))
    rows = []
    pads = {}
    for obj in objects:
        if obj.get("role") == "pad":
            pads.setdefault(obj["class_name"], []).append(decode_mask(obj, depth.shape))
    for index, obj in enumerate(targets, 1):
        row = {k: v for k, v in obj.items() if k != "mask_png"}
        row.update(number=index, role="target")
        try:
            row.update(geometry(obj, depth, intr, transform, profile))
            # Both visible inner edges must touch the mask. Missing evidence stays unknown.
            if all(len(pads.get(k, [])) == 1 for k in ("gripper_left", "gripper_right")):
                edge = cv2.dilate(decode_mask(obj, depth.shape).astype(np.uint8),
                                  np.ones((5, 5), np.uint8))
                row["pad_contact"] = all(np.count_nonzero(edge & pads[k][0]) >= 3
                                         for k in ("gripper_left", "gripper_right"))
        except ValueError as exc:
            row["geometry_error"] = str(exc)
        rows.append(row)
    return rows
