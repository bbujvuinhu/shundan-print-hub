"""Synthetic Windows CPU sets. Never alter a user's power plan or any process."""
import ctypes
from types import SimpleNamespace
import struct

import pytest

from src import ocr_schedule as o


def table(performance=6, efficient=4, siblings=2, group=0, reserved=None, parked=None):
    basic = performance * siblings
    records = []
    for i in range(basic + efficient):
        tier = int(i < basic)
        core = i - (i % siblings) if tier else i
        flags = (2 if i == reserved else 0) | int(i == parked)
        records.append(struct.pack("<IIIHBBBBBB", 32, 0, 800+i, group, i, core, 0, 0, tier, flags) + b"\0"*12)
    return b"".join(records)


def masks(monkeypatch, record, allowed=0xffff, *, power=(1,0), groups=1):
    def affinity(process, result, system):
        ctypes.cast(result, ctypes.POINTER(ctypes.c_size_t))[0] = allowed
        return 1

    def getsets(buf, capacity, needed, owner, flags):
        ctypes.cast(needed, ctypes.POINTER(ctypes.c_ulong))[0] = len(record)
        if capacity < len(record):
            return 0
        ctypes.memmove(buf, record, len(record))
        return 1

    def status(buf):
        if power is None:
            return 0
        ctypes.memmove(buf, bytes([power[0],128,255,power[1]])+b"\xff"*8, 12)
        return 1

    kernel = SimpleNamespace(GetProcessAffinityMask=affinity, GetSystemCpuSetInformation=getsets,
                             GetSystemPowerStatus=status, GetActiveProcessorGroupCount=lambda:groups)
    proxy = SimpleNamespace(**{k:getattr(ctypes,k) for k in ('c_ulong','c_size_t','c_void_p','c_ubyte','byref','create_string_buffer')},
                            windll=SimpleNamespace(kernel32=kernel))
    monkeypatch.setattr(o, "c", proxy)
    monkeypatch.setattr(o, "os", SimpleNamespace(name="nt"))
    actual = o.cpu_masks()
    assert all(mask.bit_count() >= 2 and not (mask & ~allowed) for mask in actual)
    return actual


def test_workers_on_ac_can_share_the_faster_tier_without_the_desktops_core(monkeypatch):
    # Six physical cores with two siblings each, and four of the slower tier.
    result = masks(monkeypatch, table())
    assert result == [0x0ffc]*5


def test_already_restricted_host_does_not_recover_an_excluded_sibling(monkeypatch):
    # Four performance cores plus four others. The two CPUs of the first core
    # are unavailable to this process. The second core stays for the desktop.
    result = masks(monkeypatch, table(4,4), 0x0ffc)
    assert result == [0x00f0]*2


def test_class_comes_from_the_record_not_the_cpu_number(monkeypatch):
    # Move the four lower class CPU sets to the front without changing IDs or core groupings.
    wire = bytearray(table())
    for off in range(0, len(wire), 32):
        for field in (14,15):
            wire[off+field] = (wire[off+field]+4) % 16
    assert masks(monkeypatch, bytes(wire)) == [0xffc0]*5


@pytest.mark.parametrize("power", [(0,0), (255,0), (1,1), (1,255), None])
def test_battery_or_unknown_power_keeps_prior_sharing(monkeypatch, power):
    assert masks(monkeypatch, table(), power=power) == [0xfffc]*5


def test_homogeneous_and_small_processors_keep_their_existing_limits(monkeypatch):
    assert masks(monkeypatch, table(4,0), 0xff) == [0xfc]*3
    assert masks(monkeypatch, table(2,4), 0xff) == [0xfe]*7
    assert masks(monkeypatch, table(), 0x24) == []
    assert masks(monkeypatch, table(3,5,1), 0xff) == [0xfe]*2


@pytest.mark.parametrize("data", [table(reserved=2), table()[:-32], table()+b"\x00"*32,
                                  table()[:-32]+table()[-64:-32]])
def test_reserved_incomplete_and_repeated_entries_keep_prior_sharing(monkeypatch, data):
    assert masks(monkeypatch, data) == [0xfffc]*5


def test_dont_assume_the_active_group_is_group_zero(monkeypatch):
    assert masks(monkeypatch, table(), groups=2) != [0x0ffc]*5


def test_without_topology_keep_an_os_slot(monkeypatch):
    assert masks(monkeypatch, b"", 0x05d0) == [0x05c0]*4


def test_transient_sibling_parking_does_not_recycle_the_pool(monkeypatch):
    # The entire group of CPU sets is shared. Avoid rebuilding OCR for each transient parking flag.
    assert masks(monkeypatch, table(parked=3)) == [0x0ffc]*5


def test_switching_to_battery_only_renews_workers_at_a_wave_boundary(monkeypatch):
    pool = o.Pool()
    plan = o.Plan(2, 2, "均衡")
    closed = []
    try:
        masks(monkeypatch, table())
        assert pool.configure(plan) == plan
        original = list(pool.lanes)
        for lane in original:
            lane.worker = SimpleNamespace(shutdown=lambda: closed.append(True))
        masks(monkeypatch, table(parked=5))
        pool.configure(plan)
        assert pool.lanes == original and not closed
        masks(monkeypatch, table(), power=(0, 1))
        assert pool.configure(plan) == plan
        assert len(closed) == 2
        assert [lane.mask for lane in pool.lanes] == [0xfffc, 0xfffc]
        assert all(lane.worker is None for lane in pool.lanes)
    finally:
        pool.close()
