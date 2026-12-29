"""已知设备指纹。仅在开始生成计划/执行时随机一次。"""
from __future__ import annotations

import random

from .models import DEFAULT_DEVICE_ID, DEFAULT_DEVICE_NAME, DeviceIdentity

DEVICES: tuple[DeviceIdentity, ...] = (
    DeviceIdentity(DEFAULT_DEVICE_ID, DEFAULT_DEVICE_NAME),
    DeviceIdentity("A3B1C2D4-E5F6-4A7B-8C9D-0E1F2A3B4C5D", "iPhone 15"),
    DeviceIdentity("B4C5D6E7-F8A9-4B0C-1D2E-3F4A5B6C7D8E", "iPhone 14 Pro Max"),
    DeviceIdentity("C5D6E7F8-A9B0-4C1D-2E3F-4A5B6C7D8E9F", "iPhone 13"),
    DeviceIdentity("D6E7F8A9-B0C1-4D2E-3F4A-5B6C7D8E9F0A", "iPhone 12"),
    DeviceIdentity("E7F8A9B0-C1D2-4E3F-4A5B-6C7D8E9F0A1B", "iPhone 11"),
    DeviceIdentity("F8A9B0C1-D2E3-4F4A-5B6C-7D8E9F0A1B2C", "HUAWEI Mate 60"),
    DeviceIdentity("A9B0C1D2-E3F4-4A5B-6C7D-8E9F0A1B2C3D", "HUAWEI P60"),
    DeviceIdentity("B0C1D2E3-F4A5-4B6C-7D8E-9F0A1B2C3D4E", "Xiaomi 14"),
    DeviceIdentity("C1D2E3F4-A5B6-4C7D-8E9F-0A1B2C3D4E5F", "OPPO Find X7"),
    DeviceIdentity("D2E3F4A5-B6C7-4D8E-9F0A-1B2C3D4E5F6A", "vivo X100"),
    DeviceIdentity("E3F4A5B6-C7D8-4E9F-0A1B-2C3D4E5F6A7B", "Samsung S24"),
)


def random_device(rng: random.Random | None = None) -> DeviceIdentity:
    return (rng or random).choice(DEVICES)
