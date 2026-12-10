"""Cache the factory ray projection when the Gemini reports coincident optical centres."""
import numpy as np

from capture_rgbd import factory_align
from geometry import metric, project_unit, rays


def _pixels(points, cc):
    x, y = project_unit(points[:, 0] / points[:, 2], points[:, 1] / points[:, 2], cc["coeff"])
    return x * cc["fx"] + cc["cx"], y * cc["fy"] + cc["cy"]


class FactoryRegistration:
    def __init__(self):
        self.signature = None
        self.cached = False

    def __call__(self, raw, scale, dc, cc, rotation, translation):
        # The SDK returns float32 arrays. The reference projector promotes both to float64.
        rotation = np.asarray(rotation, dtype=np.float64)
        translation = np.asarray(translation, dtype=np.float64)
        signature = (dc, cc, tuple(rotation.ravel()), tuple(translation.ravel()))
        if signature != self.signature:
            self.signature = signature
            self.cached = False
            reference = factory_align(raw, scale, dc, cc, rotation, translation)
            if np.any(translation) or cc["model"] not in ("BROWN_CONRADY", "BROWN_CONRADY_K6"):
                return reference
            self._prepare(dc, cc, rotation)
            candidate = self._apply(raw, scale, dc, cc, rotation)
            self.cached = np.array_equal(candidate, reference, equal_nan=True)
            return reference
        if self.cached:
            return self._apply(raw, scale, dc, cc, rotation)
        return factory_align(raw, scale, dc, cc, rotation, translation)

    def _prepare(self, dc, cc, rotation):
        unit = rays(dc["width"], dc["height"], dc["fx"], dc["fy"], dc["cx"], dc["cy"],
                    dc["model"], tuple(dc["coeff"])).reshape(-1, 3)
        points = unit @ rotation.T
        src = np.flatnonzero(np.isfinite(points).all(axis=1) & (points[:, 2] > 0))
        u, v = _pixels(points[src], cc)
        # Keep a pixel of padding for rays whose float32 depth scaling could round
        # across the edge. Reproject near half-pixel boundaries per exposure.
        inside = (u > -1) & (u < cc["width"]) & (v > -1) & (v < cc["height"])
        self.src = src[inside]
        self.unit = unit[self.src]
        u, v = u[inside], v[inside]
        self.u = np.rint(u).astype(int)
        self.v = np.rint(v).astype(int)
        boundaries = (np.abs(u-np.floor(u)-0.5)<.001) | (np.abs(v-np.floor(v)-0.5)<.001)
        self.edge_indices = np.flatnonzero(boundaries)
        ordinary = np.flatnonzero(~boundaries & (self.u>=0) & (self.u<cc["width"])
                                  & (self.v>=0) & (self.v<cc["height"]))
        dest = self.v[ordinary]*cc["width"] + self.u[ordinary]
        order = np.argsort(dest)
        self.src_order = ordinary[order]
        self.dest, self.starts = np.unique(dest[order], return_index=True)

    def _apply(self, raw, scale, dc, cc, rotation):
        if raw.shape != (dc["height"], dc["width"]):
            raise ValueError("native depth resolution changed")
        z = metric(raw, scale)
        if z is None:
            raise ValueError("missing depth scale")
        z = z.ravel()[self.src]
        # Match the reference float32 camera points before the float64 rigid transform.
        points = self.unit * z[:, None]
        axial = points @ rotation[2]
        h, w = cc["height"], cc["width"]
        raster = np.full(h*w, np.inf, np.float32)
        axial = axial.astype(np.float32)
        axial[~np.isfinite(axial) | (axial <= 0)] = np.inf
        if len(self.starts):
            raster[self.dest] = np.minimum.reduceat(axial[self.src_order], self.starts)
        edges = self.edge_indices[np.isfinite(axial[self.edge_indices])]
        ue, ve = _pixels(points[edges] @ rotation.T, cc)
        u, v = np.rint(ue).astype(int), np.rint(ve).astype(int)
        valid = (u>=0) & (u<w) & (v>=0) & (v<h)
        np.minimum.at(raster, v[valid]*w+u[valid], axial[edges[valid]])
        raster[~np.isfinite(raster)] = np.nan
        return raster.reshape(h,w)
