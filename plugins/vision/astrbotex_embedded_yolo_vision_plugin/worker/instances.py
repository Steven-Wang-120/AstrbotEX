"""Frame-local masks and short-lived IDs. IDs are scoped to a worker epoch."""
from packet_builder import normalized_detection


def iou(a, b):
    w, h = (max(0, min(a[i+2], b[i+2]) - max(a[i], b[i])) for i in (0, 1))
    union = sum((r[2]-r[0]) * (r[3]-r[1]) for r in (a, b)) - w*h
    return w*h / max(1, union)


class Instances:
    def __init__(self):
        self.previous = {}
        self.counter = 0

    def update(self, result, frame_id, width):
        boxes = result.boxes
        contours = [] if result.masks is None else result.masks.xy
        objects = []
        current = {}
        if boxes is not None:
            for i, (box, score, cls) in enumerate(zip(boxes.xyxy.cpu().tolist(),
                                                      boxes.conf.cpu().tolist(), boxes.cls.cpu().tolist())):
                box = [int(x) for x in box]
                name = str(result.names[int(cls)])
                overlap, match = max(((iou(box, old), tid) for tid, (label, old) in self.previous.items()
                                      if name == label), default=(0, None))
                if overlap >= .35:
                    self.previous.pop(match)
                else:
                    self.counter += 1
                    match = str(self.counter)
                current[match] = name, box
                obj = normalized_detection(frame_id=frame_id, class_name=name, confidence=score,
                                           bbox_xyxy=box, image_width=width, instance_index=i)
                obj["track_id"] = match
                # Publish a bounded contour. Render with the full model contour.
                if i < len(contours) and len(contours[i]) >= 3:
                    polygon = contours[i]
                    step = max(1, (len(polygon) + 31) // 32)
                    obj["mask_polygon"] = polygon[::step].round().astype("int32").tolist()
                objects.append(obj)
        self.previous = current
        return objects, contours

    @staticmethod
    def draw(frame, objects, contours):
        import cv2
        overlay = frame.copy()
        marks = []
        for i, obj in enumerate(objects):
            n = int(obj["track_id"])
            color = tuple(55 + n * k % 200 for k in (61, 137, 179))
            if "mask_polygon" in obj:
                cv2.fillPoly(overlay, [contours[i].astype("int32")], color)
            marks.append((obj, color))
        marked = cv2.addWeighted(frame, .55, overlay, .45, 0)
        for obj, color in marks:
            x, y, right, bottom = obj["bbox_xyxy"]
            cv2.rectangle(marked, (x, y), (right, bottom), color, 2)
            label = "#" + obj["track_id"] + " " + obj["class_name"]
            org = (max(0, x), max(18, y - 4))
            for thickness, ink in ((4, (0, 0, 0)), (2, (255, 255, 255))):
                cv2.putText(marked, label, org, cv2.FONT_HERSHEY_SIMPLEX, .6, ink, thickness, cv2.LINE_AA)
        return marked
