"""Independent ray cast into a striped four-wall room with a known camera attitude."""

import numpy as np


def box_room(width=1024, pitch=0.0, roll=0.0):
    h = width // 2
    phi = (0.5 - (np.arange(h)[:, None] + 0.5) / h) * np.pi
    theta = ((np.arange(width) + 0.5) / width - 0.5) * (2 * np.pi)
    x = np.sin(theta) * np.cos(phi)
    y = np.broadcast_to(np.sin(phi), x.shape)
    z = np.cos(theta) * np.cos(phi)
    p, r = np.deg2rad([pitch, roll])
    x, y = x * np.cos(r) - y * np.sin(r), x * np.sin(r) + y * np.cos(r)
    y, z = y * np.cos(p) + z * np.sin(p), -y * np.sin(p) + z * np.cos(p)
    wall = np.minimum(2 / np.maximum(np.abs(x), 1e-9), 1.5 / np.maximum(np.abs(z), 1e-9))
    floor = np.where(y < 0, 1.5, 1.3) / np.maximum(np.abs(y), 1e-9)
    stripe = np.where(np.abs(x) * wall > 1.999, z * wall, x * wall)
    bar = (np.floor((stripe + 0.07) / 0.27).astype(int) % 2) == 0
    color = np.where(wall < floor, np.where(bar, 198, 49), np.where(y > 0, 235, 96))
    return np.repeat(color[:, :, None].astype(np.uint8), 3, axis=2)
