"""Portable HSV evidence. Labels never determine grasp eligibility."""
import cv2
import numpy as np

COLORS = ("black", "white", "gray", "red", "orange", "yellow", "green", "cyan", "blue", "purple", "pink", "brown")


def dominant_color(image, mask):
    mask = (mask > 0).astype(np.uint8)
    inner = cv2.erode(mask, np.ones((3, 3), np.uint8))
    if inner.sum() >= 16:
        mask = inner
    pixels = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)[mask.astype(bool)]
    if not len(pixels):
        return "unknown"
    h, s, v = pixels.T
    labels = np.full(len(pixels), 3, dtype=np.uint8)
    labels[(h >= 10) & (h < 23)] = 4
    labels[(h >= 23) & (h < 35)] = 5
    labels[(h >= 35) & (h < 85)] = 6
    labels[(h >= 85) & (h < 100)] = 7
    labels[(h >= 100) & (h < 130)] = 8
    labels[(h >= 130) & (h < 155)] = 9
    labels[(h >= 155) & (h < 173)] = 10
    labels[(h >= 5) & (h < 25) & (v < 160)] = 11
    labels[s < 45] = 2
    labels[(s < 45) & (v >= 200)] = 1
    labels[v < 45] = 0
    return COLORS[int(np.bincount(labels, minlength=len(COLORS)).argmax())]
