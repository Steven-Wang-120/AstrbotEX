"""Geometry and independent Gemini checks for the three unloaded commissioning poses."""
import base64
import hashlib
import zlib

import cv2
import numpy as np

from .measure import rays, yaw_transform

WAYPOINTS = ((.200, 0., .110), (.200, 0., .058), (.200, 0., .088))


def native_planes(frame):
    jpeg = base64.b64decode(frame['jpeg'], validate=True)
    if hashlib.sha256(jpeg).hexdigest() != frame['sha256']:
        raise ValueError('empty_frame_digest')
    rgb = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    png = base64.b64decode(frame['depth_png_mm'], validate=True)
    mm = cv2.imdecode(np.frombuffer(png, np.uint8), cv2.IMREAD_UNCHANGED)
    k = frame['intrinsics']
    if (mm is None or mm.dtype != np.uint16 or rgb is None or rgb.shape[:2] != mm.shape
            or mm.shape != (k['height'], k['width'])):
        raise ValueError('empty_route_invalid_pair')
    gray = cv2.GaussianBlur(cv2.cvtColor(rgb, cv2.COLOR_BGR2GRAY), (5, 5), 0)
    b, g, r = cv2.split(rgb.astype(np.int16))
    return gray < 74, 2*g-b-r > 32, mm


def marker_windows(dark, min_circularity=.60):
    height, width = dark.shape
    contours = cv2.findContours(dark.astype('uint8'),cv2.RETR_LIST,cv2.CHAIN_APPROX_SIMPLE)[0]
    for contour in contours:
        area = cv2.contourArea(contour)
        if not 12 <= area <= 420:
            continue
        length = cv2.arcLength(contour,True)
        if 4*np.pi*area / max(1,length**2) < min_circularity:
            continue
        (x,y),radius = cv2.minEnclosingCircle(contour)
        u,v = round(x),round(y)
        h = int(np.ceil(radius))+4
        if min(u-h,v-h,width-u-h-1,height-v-h-1) >= 0:
            yield x,y,radius,u,v,h


def compact_exposure(frame):
    """Send every pixel used by the marker detector; retain native RGB-D on the Nano."""
    dark, green, mm = native_planes(frame)
    # Cover every candidate in the native image. Station recomputes the windows from
    # the complete dark mask and rejects a packet missing any required support.
    coverage = np.zeros(dark.shape, dtype=bool)
    for _,_,_,u,v,h in marker_windows(dark):
        coverage[max(0,v-h-1):v+h+2,max(0,u-h-1):u+h+2] = True
    green &= coverage
    def encode(array):
        return base64.b64encode(zlib.compress(array.tobytes(), 1)).decode()
    out = {k:v for k,v in frame.items() if k not in ('jpeg', 'depth_png_mm')}
    out['marker_min_circularity'] = .60
    out['marker_coverage'] = encode(np.packbits(coverage))
    out['marker_planes'] = [encode(np.packbits(dark)), encode(np.packbits(green)),
                            encode(mm[green].astype('<u2', copy=False))]
    return out


def unpack_planes(frame):
    k = frame['intrinsics']
    shape = (k['height'], k['width'])
    pixels = shape[0] * shape[1]
    if min(shape) < 1 or pixels > 4096*2160:
        raise ValueError('empty_route_image_size')
    def decode(encoded, size):
        compressed = base64.b64decode(encoded, validate=True)
        reader = zlib.decompressobj()
        data = reader.decompress(compressed, size + 1)
        if len(data) != size or not reader.eof or reader.unused_data:
            raise ValueError('empty_route_plane_size')
        return data
    dark_wire, green_wire, mm_wire = frame['marker_planes']
    def mask(wire):
        packed = np.frombuffer(decode(wire, (pixels + 7)//8), np.uint8)
        return np.unpackbits(packed, count=pixels).reshape(shape).astype(bool)
    dark, green = mask(dark_wire), mask(green_wire)
    if 'marker_coverage' in frame:
        coverage = mask(frame['marker_coverage'])
        cutoff = frame.get('marker_min_circularity', .64)
        if cutoff not in (.60, .64):
            raise ValueError('unsupported_marker_circularity')
        for _,_,_,u,v,h in marker_windows(dark, cutoff):
            if not coverage[v-h:v+h+1,u-h:u+h+1].all():
                raise ValueError('empty_route_missing_marker_pixels')
    mm = np.zeros(shape, np.uint16)
    mm[green] = np.frombuffer(decode(mm_wire, 2*int(green.sum())), '<u2')
    return dark, green, mm


class EmptyView:
    def __init__(self, frame, planner):
        p = planner.p
        if (frame['device'] != p['camera_serial'] or frame['identity']['camera_id'] != 'camera1'
                or frame['depth_key'] != frame['identity'] or not frame['validated_exposure']):
            raise ValueError('empty_route_unverified_rgbd')
        self.min_circularity = frame.get('marker_min_circularity', .64) if 'marker_planes' in frame else .60
        self.k = frame['intrinsics']
        self.dark, self.green, depth = (unpack_planes(frame) if 'marker_planes' in frame
                                       else native_planes(frame))
        self.z = depth.astype(float) / 1000 - p['depth_bias_m']
        self.z[depth == 0] = np.nan
        self.raw = np.asarray(frame['raw'],float)
        self.tcp = planner.checked(self.raw)
        self.turn = yaw_transform((self.raw[0]-planner.zero[0])/planner.scale[0])
        self.t = self.turn @ np.array(p['T_turntable_rgb'])

    def screws(self):
        """Circular dark fasteners with a painted, depth-supported annulus."""
        points = []
        for x,y,radius,u,v,h in marker_windows(self.dark, self.min_circularity):
            ys,xs = np.mgrid[v-h:v+h+1,u-h:u+h+1]
            rr = np.hypot(xs-x,ys-y)
            ring = (rr>radius)&(rr<radius+3.5)&self.green[ys,xs]
            depth = self.z[ys[ring],xs[ring]]
            depth = depth[np.isfinite(depth)]
            if len(depth)<12 or np.median(abs(depth-np.median(depth)))>.003:
                continue
            point = (rays([[x,y]],self.k)[0]*np.median(depth)) @ self.t[:3,:3].T+self.t[:3,3]
            offset = (point-self.tcp) @ self.turn[:3,:3]
            if np.all(np.abs(offset)<[.060,.105,.065]):
                points.append(offset)
        if len(points)<3:
            raise ValueError('empty_route_screws_not_visible')
        return np.asarray(points)


def screw_motion_error(reference, observed, tcp_error):
    """Match distinct marker identities and compare observed to requested displacement."""
    from scipy.spatial.distance import cdist
    distances = cdist(reference, observed)
    match = distances.argmin(axis=1)
    # A match must be unique in both directions within the acceptance radius.
    if (len(set(match))!=len(match) or np.any((distances<=.008).sum(axis=1)!=1)
            or not np.all(distances.argmin(axis=0)[match]==np.arange(len(match)))):
        raise ValueError('empty_route_screw_identity_changed')
    errors = np.linalg.norm(observed[match]-reference+tcp_error,axis=1)
    return float(np.max(errors))
