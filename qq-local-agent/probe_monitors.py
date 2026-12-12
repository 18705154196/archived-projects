# -*- coding: utf-8 -*-
"""只读探测：用 CCD API 列出全部显示路径（含未启用的），看有没有闲置虚拟屏可用。

不调用 SetDisplayConfig，不改任何显示配置。
"""
import ctypes
from ctypes import wintypes

u32 = ctypes.WinDLL("user32", use_last_error=True)

QDC_ONLY_ACTIVE_PATHS = 0x00000002
QDC_ALL_PATHS = 0x00000001
DISPLAYCONFIG_DEVICE_INFO_GET_TARGET_NAME = 2
DISPLAYCONFIG_DEVICE_INFO_GET_ADAPTER_NAME = 1
DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME = 4
DISPLAYCONFIG_OUTPUT_TECHNOLOGY_INTERNAL = 0x80000000


class LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class DISPLAYCONFIG_PATH_SOURCE_INFO(ctypes.Structure):
    _fields_ = [("adapterId", LUID), ("id", wintypes.UINT),
                ("modeInfoIdx", wintypes.UINT), ("statusFlags", wintypes.UINT)]


class DISPLAYCONFIG_RATIONAL(ctypes.Structure):
    _fields_ = [("Numerator", wintypes.UINT), ("Denominator", wintypes.UINT)]


class DISPLAYCONFIG_PATH_TARGET_INFO(ctypes.Structure):
    _fields_ = [("adapterId", LUID), ("id", wintypes.UINT),
                ("modeInfoIdx", wintypes.UINT),
                ("outputTechnology", wintypes.UINT),
                ("rotation", wintypes.UINT),
                ("scaling", wintypes.UINT),
                ("refreshRate", DISPLAYCONFIG_RATIONAL),
                ("scanLineOrdering", wintypes.UINT),
                ("targetAvailable", wintypes.BOOL),
                ("statusFlags", wintypes.UINT)]


class DISPLAYCONFIG_PATH_INFO(ctypes.Structure):
    _fields_ = [("sourceInfo", DISPLAYCONFIG_PATH_SOURCE_INFO),
                ("targetInfo", DISPLAYCONFIG_PATH_TARGET_INFO),
                ("flags", wintypes.UINT)]


class DISPLAYCONFIG_DEVICE_INFO_HEADER(ctypes.Structure):
    _fields_ = [("type", wintypes.UINT), ("size", wintypes.UINT),
                ("adapterId", LUID), ("id", wintypes.UINT)]


class DISPLAYCONFIG_TARGET_DEVICE_NAME(ctypes.Structure):
    _fields_ = [("header", DISPLAYCONFIG_DEVICE_INFO_HEADER),
                ("flags", wintypes.UINT),
                ("outputTechnology", wintypes.UINT),
                ("edidManufactureId", ctypes.c_ushort),
                ("edidProductCodeId", ctypes.c_ushort),
                ("connectorInstance", wintypes.UINT),
                ("monitorFriendlyDeviceName", ctypes.c_wchar * 64),
                ("monitorDevicePath", ctypes.c_wchar * 128)]


class DISPLAYCONFIG_ADAPTER_NAME(ctypes.Structure):
    _fields_ = [("header", DISPLAYCONFIG_DEVICE_INFO_HEADER),
                ("adapterDevicePath", ctypes.c_wchar * 128)]


def query(flags):
    n_paths, n_modes = wintypes.UINT(), wintypes.UINT()
    if u32.GetDisplayConfigBufferSizes(flags, ctypes.byref(n_paths),
                                       ctypes.byref(n_modes)) != 0:
        raise OSError("GetDisplayConfigBufferSizes failed")
    paths = (DISPLAYCONFIG_PATH_INFO * n_paths.value)()
    modes = (ctypes.c_byte * (n_modes.value * 64))()
    rc = u32.QueryDisplayConfig(flags, ctypes.byref(n_paths), paths,
                                ctypes.byref(n_modes), modes, None)
    if rc != 0:
        raise OSError("QueryDisplayConfig rc=%d" % rc)
    return paths[:n_paths.value]


def target_name(ti):
    t = DISPLAYCONFIG_TARGET_DEVICE_NAME()
    t.header.type = DISPLAYCONFIG_DEVICE_INFO_GET_TARGET_NAME
    t.header.size = ctypes.sizeof(t)
    t.header.adapterId = ti.adapterId
    t.header.id = ti.id
    if u32.DisplayConfigGetDeviceInfo(ctypes.byref(t)) == 0:
        return t.monitorFriendlyDeviceName, t.monitorDevicePath
    return "?", "?"


def adapter_name(ai):
    a = DISPLAYCONFIG_ADAPTER_NAME()
    a.header.type = DISPLAYCONFIG_DEVICE_INFO_GET_ADAPTER_NAME
    a.header.size = ctypes.sizeof(a)
    a.header.adapterId = ai
    a.header.id = 0
    if u32.DisplayConfigGetDeviceInfo(ctypes.byref(a)) == 0:
        return a.adapterDevicePath
    return "?"


def main():
    active = query(QDC_ONLY_ACTIVE_PATHS)
    allp = query(QDC_ALL_PATHS)
    print("active 路径 %d 条 / 全部可用路径 %d 条" % (len(active), len(allp)))
    print("显示器数量(GetSystemMetrics) =", u32.GetSystemMetrics(80))
    print()

    act_keys = {(p.targetInfo.adapterId.LowPart, p.targetInfo.id) for p in active}

    print("=== 全部路径 ===")
    for i, p in enumerate(allp):
        ti = p.targetInfo
        key = (ti.adapterId.LowPart, ti.id)
        name, path = target_name(ti)
        ad = adapter_name(ti.adapterId)
        used = key in act_keys
        print("[%2d] %-4s target=%d avail=%s inuse=%s tech=0x%X" % (
            i, "在用" if used else "空闲", ti.id,
            bool(ti.targetAvailable), ti.statusFlags & 0x1, ti.outputTechnology))
        print("      显示器: %s" % (name or "(空)"))
        print("      适配器: %s" % ad.split("\\")[-1][:60])
        print("      设备路径: %s" % (path or "(空)")[:90])
        print("      source id=%d  flags=0x%X" % (p.sourceInfo.id, p.flags))

    # 找出「可用但未用」且来自 Oray 的虚拟屏
    idle = []
    for p in allp:
        ti = p.targetInfo
        key = (ti.adapterId.LowPart, ti.id)
        if key in act_keys:
            continue
        if not ti.targetAvailable:
            continue
        ad = adapter_name(ti.adapterId).lower()
        if "oray" in ad or "idd" in ad:
            idle.append(p)
    print()
    print("=== 可启用且属于虚拟显示器（Oray/IDD）的空闲输出：%d 个 ===" % len(idle))
    for p in idle:
        name, _ = target_name(p.targetInfo)
        print("  target id=%d  %s" % (p.targetInfo.id, name or "(无名字)"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
