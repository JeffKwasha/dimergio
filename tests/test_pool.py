"""MountTable: /proc/mounts parsing, prefix resolution, volume roots."""

from pathlib import Path

from dimergio.model import Branch
from dimergio.pool import Mount, MountTable


def _mount(source, mountpoint, fstype="btrfs", subvol=""):
    return Mount(source=source, mountpoint=Path(mountpoint), fstype=fstype, subvol=subvol)


def test_mount_for_exact_and_nested_longest_prefix():
    table = MountTable([
        _mount("/dev/sda1", "/mnt"),
        _mount("/dev/nvme1n1p1", "/mnt/@/n128", fstype="ext4"),
    ])

    assert table.mount_for(Path("/mnt/@/n128")).source == "/dev/nvme1n1p1"
    assert table.mount_for(Path("/mnt/@/n128/ai")).source == "/dev/nvme1n1p1"
    assert table.mount_for(Path("/mnt/other")).source == "/dev/sda1"
    assert table.mount_for(Path("/elsewhere")) is None


def test_device_for_subdirectory_branch():
    table = MountTable([_mount("/dev/nvme1n1p1", "/mnt/@/n128", fstype="ext4")])

    assert table.device_for(Path("/mnt/@/n128/ai")) == "nvme1n1p1"


def test_read_decodes_octal_escapes_and_dedupes_mountpoints(tmp_path):
    mounts = tmp_path / "mounts"
    mounts.write_text(
        "/dev/sda1 /mnt/with\\040space ext4 rw 0 0\n"
        "AIM /mnt/ai fuse.mergerfs rw 0 0\n"
        "AIM /mnt/ai fuse.mergerfs rw 0 0\n"
        "/dev/sdb1 /mnt/ai fuse.mergerfs rw 0 0\n"
    )

    table = MountTable.read(mounts)

    assert table.mount_for(Path("/mnt/with space")) is not None
    assert table.mergerfs_mountpoints()[0].mountpoint == Path("/mnt/ai")
    # Stacked mountpoints collapse to the last entry.
    assert table.mount_for(Path("/mnt/ai")).source == "/dev/sdb1"


def test_volume_roots_subvolume_and_subdirectory_of_subvolume():
    table = MountTable([
        _mount("/dev/dm-3", "/mnt/dev/HGST_r1", subvol="/"),
        _mount("/dev/dm-3", "/mnt/@/r1_ai", subvol="/@/ai"),
        _mount("/dev/nvme1n1p1", "/mnt/@/n128", fstype="ext4"),
    ])
    branches = [
        Branch(path=Path("/mnt/@/r1_ai"), device="dm-3", rotational=True),
        Branch(path=Path("/mnt/@/r1_ai/sub"), device="dm-3", rotational=True),
        Branch(path=Path("/mnt/@/n128/ai"), device="nvme1n1p1", rotational=False),
    ]

    assert table.volume_roots(branches) == [
        (Path("/mnt/dev/HGST_r1"), Path("@/ai")),
        (Path("/mnt/dev/HGST_r1"), Path("@/ai/sub")),
    ]
