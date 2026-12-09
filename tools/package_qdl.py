#!/usr/bin/env python3
"""
package_qdl.py

Packages LineageOS 24 (Android 17) for Arduino Uno Q (Imola) into a
distribution-ready image package matching the official Arduino / Armbian layout.

Package Layout:
  arduino-images/
  ├── disk-sdcard.img.esp       # 512MB EFI/boot partition (P67: boot.scr, Image, ramdisk, dtb)
  ├── disk-sdcard.img.root      # 4096MB Root/OS partition (P69: rootfs)
  └── flash/                    # Qualcomm firmware, programmer, partition tables & XMLs
      ├── prog_firehose_ddr.elf # EDL programmer
      ├── rawprogram0.xml       # References ../disk-sdcard.img.esp & ../disk-sdcard.img.root
      ├── rawprogram0.nouser.xml# Flashes without wiping userdata
      ├── patch0.xml            # GPT disk sizing patches
      ├── gpt_main0.bin, gpt_backup0.bin
      └── ... (Qualcomm binaries: xbl, tz, hyp, abl/u-boot, rpm, etc.)

Flashing compatibility:
  - Official arduino-flasher-cli / Armbian Imager
  - Standard Qualcomm EDL tools (qdl):
      cd <package_dir>/flash
      qdl --storage emmc prog_firehose_ddr.elf rawprogram0.xml patch0.xml
"""

import argparse
import os
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
import xml.etree.ElementTree as ET
import zlib

# Release archive naming prefix (defaults to LineageOS-24.0-imola-, can be overridden via RELEASE_PREFIX)
RELEASE_PREFIX = os.environ.get("RELEASE_PREFIX", "LineageOS-24.0-imola-")

# Default disk geometry for 32GB eMMC on Arduino Uno Q
TOTAL_DISK_SECTORS = 61071360  # ~29.1 GiB usable
LAST_USABLE_LBA = TOTAL_DISK_SECTORS - 34  # 61071326

# Partition Layout (Sectors: 512 bytes each)
# P67: efi (512MB)
EFI_START_SECTOR = 985408
EFI_SECTORS = 1048576  # 512 MB
EFI_END_SECTOR = EFI_START_SECTOR + EFI_SECTORS - 1  # 2033983

# P68: metadata (64MB), moved before rootfs
METADATA_START_SECTOR = 2033984
METADATA_SECTORS = 131072  # 64 MB
METADATA_END_SECTOR = METADATA_START_SECTOR + METADATA_SECTORS - 1  # 2165055

# P69: rootfs (4096MB)
ROOTFS_START_SECTOR = METADATA_END_SECTOR + 1
ROOTFS_SECTORS = 8388608  # 4096 MB
ROOTFS_END_SECTOR = ROOTFS_START_SECTOR + ROOTFS_SECTORS - 1  # 10553663

# P70: userdata (fill remaining eMMC up to LAST_USABLE_LBA)
# The end LBA baked into the .bin files assumes 32GB; patch0.xml rewrites it to
# NUM_DISK_SECTORS-34 at flash time so 16GB boards get a valid userdata too.
USERDATA_START_SECTOR = 10553664
USERDATA_END_SECTOR = LAST_USABLE_LBA
USERDATA_SECTORS = USERDATA_END_SECTOR - USERDATA_START_SECTOR + 1  # ~24.09 GB on 32GB
USERDATA_ENTRY_INDEX = 69  # P70

if ROOTFS_END_SECTOR + 1 != USERDATA_START_SECTOR:
    raise ValueError("rootfs and userdata partition boundaries are not contiguous")

LINUX_FS_GUID = uuid.UUID("0fc63daf-8483-4772-8e79-3d69d8477de4").bytes_le


def make_uimage_script(script_text: str) -> bytes:
    """Wraps shell script text in a standard U-Boot script uImage header with 8-byte subheader."""
    script_bytes = script_text.encode("utf-8")
    # U-Boot cmd/source.c expects an 8-byte subheader before the script text:
    # 4 bytes: length of script string (uint32 big-endian)
    # 4 bytes: padding/reserved (0x00000000)
    payload = struct.pack(">II", len(script_bytes), 0) + script_bytes
    size = len(payload)
    dcrc = zlib.crc32(payload) & 0xFFFFFFFF
    t = int(time.time())
    hdr_no_crc = struct.pack(">IIIIIIIBBBB32s", 0x27051956, 0, t, size, 0, 0, dcrc, 5, 2, 6, 0, b"")
    hcrc = zlib.crc32(hdr_no_crc) & 0xFFFFFFFF
    hdr = struct.pack(">IIIIIIIBBBB32s", 0x27051956, hcrc, t, size, 0, 0, dcrc, 5, 2, 6, 0, b"")
    return hdr + payload


def make_uimage_ramdisk(ramdisk_bytes: bytes) -> bytes:
    """Wraps ramdisk in a standard U-Boot ramdisk uImage header (uInitrd)."""
    size = len(ramdisk_bytes)
    dcrc = zlib.crc32(ramdisk_bytes) & 0xFFFFFFFF
    t = int(time.time())
    # magic 0x27051956, os: 5 (Linux), arch: 2 (ARM), type: 3 (Ramdisk), comp: 0 (None)
    hdr_no_crc = struct.pack(">IIIIIIIBBBB32s", 0x27051956, 0, t, size, 0, 0, dcrc, 5, 2, 3, 0, b"")
    hcrc = zlib.crc32(hdr_no_crc) & 0xFFFFFFFF
    hdr = struct.pack(">IIIIIIIBBBB32s", 0x27051956, hcrc, t, size, 0, 0, dcrc, 5, 2, 3, 0, b"")
    return hdr + ramdisk_bytes


def create_gpt_entry(name, first_lba, last_lba, type_guid_bytes=LINUX_FS_GUID, flags=0):
    uniq_guid = uuid.uuid4().bytes_le
    name_bytes = name.encode("utf-16le").ljust(72, b"\x00")[:72]
    return struct.pack("<16s16sQQQ", type_guid_bytes, uniq_guid, first_lba, last_lba, flags) + name_bytes


def update_gpt_header_crc(data, header_offset, entry_array):
    """Update a GPT header's partition-array CRC and header CRC in-place."""
    header_size = struct.unpack_from("<I", data, header_offset + 12)[0]
    if header_size < 92 or header_offset + header_size > len(data):
        raise ValueError("invalid GPT header size")

    partition_array_crc = zlib.crc32(entry_array) & 0xFFFFFFFF
    struct.pack_into("<I", data, header_offset + 88, partition_array_crc)

    struct.pack_into("<I", data, header_offset + 16, 0)
    header_crc = zlib.crc32(data[header_offset:header_offset + header_size]) & 0xFFFFFFFF
    struct.pack_into("<I", data, header_offset + 16, header_crc)


def patch_gpt_tables(qcombin_board_dir, flash_dir):
    src_main = os.path.join(qcombin_board_dir, "gpt_main0.bin")
    src_backup = os.path.join(qcombin_board_dir, "gpt_backup0.bin")

    with open(src_main, "rb") as f:
        main_data = bytearray(f.read())
    with open(src_backup, "rb") as f:
        backup_data = bytearray(f.read())

    # GPT Partition Entries start at sector 2 (offset 1024) in gpt_main0.bin
    # P67 (index 66): efi (512MB)
    # P68 (index 67): metadata (64MB)
    # P69 (index 68): rootfs (4096MB)
    # P70 (index 69): userdata (~24.1GB)

    entry_metadata = create_gpt_entry("metadata", METADATA_START_SECTOR, METADATA_END_SECTOR, LINUX_FS_GUID, 0)
    entry_rootfs = create_gpt_entry("rootfs", ROOTFS_START_SECTOR, ROOTFS_END_SECTOR, LINUX_FS_GUID, 0)
    entry_userdata = create_gpt_entry("userdata", USERDATA_START_SECTOR, USERDATA_END_SECTOR, LINUX_FS_GUID, 0)

    # Insert into main GPT (offset = 1024 + idx * 128)
    main_data[1024 + 67 * 128 : 1024 + 68 * 128] = entry_metadata
    main_data[1024 + 68 * 128 : 1024 + 69 * 128] = entry_rootfs
    main_data[1024 + 69 * 128 : 1024 + 70 * 128] = entry_userdata

    primary_header_offset = 512
    primary_num_entries = struct.unpack_from("<I", main_data, primary_header_offset + 80)[0]
    primary_entry_size = struct.unpack_from("<I", main_data, primary_header_offset + 84)[0]
    primary_entries_size = primary_num_entries * primary_entry_size
    primary_entries = main_data[1024:1024 + primary_entries_size]

    # Finalize primary geometry and CRCs so the generated binary is valid before flashing.
    struct.pack_into("<Q", main_data, primary_header_offset + 32, TOTAL_DISK_SECTORS - 1)
    struct.pack_into("<Q", main_data, primary_header_offset + 48, LAST_USABLE_LBA)
    update_gpt_header_crc(main_data, primary_header_offset, primary_entries)

    # Backup GPT entries mirror the complete primary partition-entry array.
    backup_data[0:primary_entries_size] = primary_entries

    backup_header_offset = 32 * 512
    backup_num_entries = struct.unpack_from("<I", backup_data, backup_header_offset + 80)[0]
    backup_entry_size = struct.unpack_from("<I", backup_data, backup_header_offset + 84)[0]
    if (backup_num_entries, backup_entry_size) != (primary_num_entries, primary_entry_size):
        raise ValueError("primary and backup GPT entry formats differ")

    # Finalize backup geometry and CRCs. The backup entry array ends 33 sectors
    # before the final disk sector.
    struct.pack_into("<Q", backup_data, backup_header_offset + 24, TOTAL_DISK_SECTORS - 1)
    struct.pack_into("<Q", backup_data, backup_header_offset + 32, 1)
    struct.pack_into("<Q", backup_data, backup_header_offset + 48, LAST_USABLE_LBA)
    struct.pack_into("<Q", backup_data, backup_header_offset + 72, TOTAL_DISK_SECTORS - 33)
    update_gpt_header_crc(backup_data, backup_header_offset, backup_data[:primary_entries_size])

    dst_main = os.path.join(flash_dir, "gpt_main0.bin")
    dst_backup = os.path.join(flash_dir, "gpt_backup0.bin")

    with open(dst_main, "wb") as f:
        f.write(main_data)
    with open(dst_backup, "wb") as f:
        f.write(backup_data)

    print(f"[+] Successfully generated Android GPT tables in flash/:")
    print(f"    - P67 efi:      {EFI_START_SECTOR} .. {EFI_END_SECTOR} (512 MB)")
    print(f"    - P68 metadata: {METADATA_START_SECTOR} .. {METADATA_END_SECTOR} (64 MB)")
    print(f"    - P69 rootfs:   {ROOTFS_START_SECTOR} .. {ROOTFS_END_SECTOR} (4096 MB)")
    print(f"    - P70 userdata: {USERDATA_START_SECTOR} .. {USERDATA_END_SECTOR} (~{(USERDATA_SECTORS*512)/(1024**3):.2f} GB on 32GB; end patched to disk size at flash)")


def write_patch0(src_patch0, dst_patch0):
    """Copy stock patch0.xml, adding patches that grow userdata to the end of the disk.

    The stock file only fixes GPT headers. Our userdata entry's ending LBA
    (byte 40 of the entry) must also track NUM_DISK_SECTORS, otherwise it
    points past the end of 16GB eMMC and the kernel drops the partition.
    The new patches go before the stock CRC patches so the CRCs cover them.
    """
    tree = ET.parse(src_patch0)
    root = tree.getroot()

    entry_byte = USERDATA_ENTRY_INDEX * 128 + 40
    main_sector = 2 + entry_byte // 512      # entry array starts at LBA 2
    backup_sector = entry_byte // 512        # entry array starts at NUM_DISK_SECTORS-33
    byte_offset = entry_byte % 512

    common = {"physical_partition_number": "0", "size_in_bytes": "8",
              "value": "NUM_DISK_SECTORS-34.", "SECTOR_SIZE_IN_BYTES": "512"}
    targets = [
        ("gpt_main0.bin", str(main_sector), "Update Primary GPT userdata LastLBA."),
        ("DISK", str(main_sector), "Update Primary GPT userdata LastLBA."),
        ("gpt_backup0.bin", str(backup_sector), "Update Backup GPT userdata LastLBA."),
        ("DISK", f"NUM_DISK_SECTORS-{33 - backup_sector}.", "Update Backup GPT userdata LastLBA."),
    ]
    new = []
    for filename, start_sector, what in targets:
        el = ET.Element("patch", {"start_sector": start_sector, "byte_offset": str(byte_offset),
                                  **common, "filename": filename, "what": what})
        el.tail = "\n  "
        new.append(el)

    children = list(root)
    first_crc = next(i for i, c in enumerate(children) if "CRC32" in c.get("value", ""))
    for i, el in enumerate(new):
        root.insert(first_crc + i, el)
    tree.write(dst_patch0, xml_declaration=True, encoding="utf-8")


def build_efi_image(out_path, kernel_path, ramdisk_path, dtb_path, cmdline):
    print(f"[*] Building 512MB boot partition ({out_path})...")

    mkfs_vfat = shutil.which("mkfs.vfat") or "/usr/sbin/mkfs.vfat"
    if not os.path.isfile(mkfs_vfat) and not shutil.which("mkfs.vfat"):
        sys.exit("[-] ERROR: 'mkfs.vfat' is required. Run: sudo apt install -y dosfstools")

    mcopy = shutil.which("mcopy")
    mmd = shutil.which("mmd")
    if not mcopy or not mmd:
        sys.exit("[-] ERROR: 'mtools' (mcopy, mmd) is required.\n    Please run: sudo apt install -y mtools")

    # 1. Allocate 512MB empty image
    with open(out_path, "wb") as f:
        f.truncate(512 * 1024 * 1024)

    # 2. Format as FAT32
    cmd = [mkfs_vfat, "-F", "32", "-n", "EFI", out_path]
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL)

    # 3. Create /extlinux directory
    subprocess.run([mmd, "-i", out_path, "::/extlinux"], check=True, stdout=subprocess.DEVNULL)

    # 4. Generate boot configs
    with tempfile.TemporaryDirectory() as tmp_dir:
        # A) Native U-Boot boot.cmd & boot.scr
        boot_cmd_text = (
            "# LineageOS 24 U-Boot Boot Script for Arduino Uno Q (Imola)\n"
            'setenv kernel_addr_r "0x42000000"\n'
            'setenv fdt_addr_r "0x48000000"\n'
            'setenv ramdisk_addr_r "0x82000000"\n'
            'setenv devtype "mmc"\n'
            'setenv devnum "0"\n'
            'test -n "${distro_bootpart}" || setenv distro_bootpart "43"\n'
            f'setenv bootargs "{cmdline}"\n'
            "load ${devtype} ${devnum}:${distro_bootpart} ${kernel_addr_r} Image\n"
            "load ${devtype} ${devnum}:${distro_bootpart} ${ramdisk_addr_r} ramdisk.img\n"
            "setenv ramdisk_size ${filesize}\n"
            "load ${devtype} ${devnum}:${distro_bootpart} ${fdt_addr_r} dtb.img\n"
            'echo "Booting Android"\n'
            "booti ${kernel_addr_r} ${ramdisk_addr_r}:${ramdisk_size} ${fdt_addr_r}\n"
        )
        boot_cmd_file = os.path.join(tmp_dir, "boot.cmd")
        with open(boot_cmd_file, "w") as f:
            f.write(boot_cmd_text)

        boot_scr_file = os.path.join(tmp_dir, "boot.scr")
        with open(boot_scr_file, "wb") as f:
            f.write(make_uimage_script(boot_cmd_text))

        # B) extlinux.conf
        extlinux_conf_text = (
            "default LineageOS\n"
            "timeout 10\n"
            "\n"
            "label LineageOS\n"
            "  menu label LineageOS 24 (Android 17)\n"
            "  kernel /Image\n"
            "  initrd /ramdisk.img\n"
            "  fdt /dtb.img\n"
            f"  append {cmdline}\n"
        )
        extlinux_conf_file = os.path.join(tmp_dir, "extlinux.conf")
        with open(extlinux_conf_file, "w") as f:
            f.write(extlinux_conf_text)

        # C) uInitrd (uImage wrapped ramdisk)
        uinitrd_file = os.path.join(tmp_dir, "uInitrd")
        with open(ramdisk_path, "rb") as rf:
            ramdisk_data = rf.read()
        with open(uinitrd_file, "wb") as uf:
            uf.write(make_uimage_ramdisk(ramdisk_data))

        # 5. Copy boot configs and OS artifacts into FAT32 partition
        subprocess.run([mcopy, "-i", out_path, boot_cmd_file, "::/boot.cmd"], check=True)
        subprocess.run([mcopy, "-i", out_path, boot_scr_file, "::/boot.scr"], check=True)
        subprocess.run([mcopy, "-i", out_path, extlinux_conf_file, "::/extlinux/extlinux.conf"], check=True)
        subprocess.run([mcopy, "-i", out_path, kernel_path, "::/Image"], check=True)
        subprocess.run([mcopy, "-i", out_path, ramdisk_path, "::/ramdisk.img"], check=True)
        subprocess.run([mcopy, "-i", out_path, uinitrd_file, "::/uInitrd"], check=True)
        subprocess.run([mcopy, "-i", out_path, dtb_path, "::/dtb.img"], check=True)
        subprocess.run([mcopy, "-i", out_path, dtb_path, "::/qrb2210-arduino-imola.dtb"], check=True)

    print(f"[+] disk-sdcard.img.esp created successfully ({os.path.getsize(out_path) // (1024*1024)} MB).")
    print(f"    - Native U-Boot Script:     /boot.scr (with 8-byte subheader)")
    print(f"    - Extlinux Config:          /extlinux/extlinux.conf")
    print(f"    - Android Kernel Image:     /Image")
    print(f"    - Ramdisk / uInitrd:        /ramdisk.img & /uInitrd")
    print(f"    - Device Tree Blob:         /dtb.img & /qrb2210-arduino-imola.dtb")


def process_super_image(src_super, dst_super, simg2img_bin):
    print(f"[*] Processing super image: {src_super} -> {dst_super}")
    with open(src_super, "rb") as f:
        magic = f.read(4)

    is_sparse = (magic == b"\x3a\xff\x26\xed")
    if is_sparse:
        print("[*] super.img is an Android sparse image. Converting to raw unsparse image...")
        if not simg2img_bin or not os.path.isfile(simg2img_bin):
            sys.exit(f"[-] ERROR: simg2img binary not found! Needed to unsparse {src_super}")
        subprocess.run([simg2img_bin, src_super, dst_super], check=True)
    else:
        print("[*] super.img is already a raw image. Copying...")
        if os.path.exists(dst_super):
            os.remove(dst_super)
        shutil.copy2(src_super, dst_super)

    print(f"[+] disk-sdcard.img.root ready (size: {os.path.getsize(dst_super) // (1024*1024)} MB).")


def main():
    parser = argparse.ArgumentParser(description="Package LineageOS 24 for Arduino Uno Q into official release format")
    parser.add_argument("--top", default=None, help="Path to Android build root directory")
    parser.add_argument("--out-dir", default=None, help="Target directory for release package (defaults to product_out/arduino-images)")
    parser.add_argument("--desktop", action="store_true", help="Package directly to ~/Desktop/arduino-images")
    parser.add_argument("--qcombin-dir", default=None, help="Path to qcombin/Agatti directory")
    parser.add_argument("--skip-super", action="store_true", help="Skip super.img processing (faster for testing)")
    parser.add_argument(
        "--archive",
        choices=["tar.zst", "tar.xz", "zip", "none"],
        default="tar.zst",
        help="Compress release package into an archive (default: tar.zst, 'none' to skip)",
    )
    parser.add_argument(
        "--cmdline",
        default=(
            "earlycon console=tty0 console=ttyMSM0,115200n8 init=/init "
            "clk_ignore_unused pd_ignore_unused "
            "androidboot.hardware=imola androidboot.boot_devices=soc@0/4744000.mmc "
            "androidboot.force_super_partition=rootfs "
            "androidboot.verifiedbootstate=orange androidboot.slot_suffix=_a "
            "androidboot.selinux=permissive efi=noruntime "
            "androidboot.serialno=imola0001 "
            "firmware_class.path=/vendor/firmware,/vendor/firmware/qcom "
            "vt.global_cursor_default=0 "
            "printk.devkmsg=on loglevel=7"
        ),
        help="Kernel command line to embed in /boot.scr",
    )

    args = parser.parse_args()

    # Detect Android build root
    if args.top:
        top_dir = os.path.abspath(args.top)
    else:
        script_dir = os.path.dirname(os.path.abspath(__file__))
        top_dir = os.path.abspath(os.path.join(script_dir, "../../../.."))

    product_out = os.path.join(top_dir, "out/target/product/imola")
    if not os.path.isdir(product_out):
        sys.exit(f"[-] ERROR: Product out directory not found: {product_out}\n    Please build the target first (m bootimage superimage).")

    # Detect Qcombin directory
    qcombin_candidates = [
        args.qcombin_dir,
        os.path.join(top_dir, "vendor/arduino/imola/qcombin/Agatti"),
    ]
    qcombin_dir = None
    for cand in qcombin_candidates:
        if cand and os.path.isdir(cand) and os.path.isfile(os.path.join(cand, "prog_firehose_ddr.elf")):
            qcombin_dir = os.path.abspath(cand)
            break

    if not qcombin_dir:
        sys.exit("[-] ERROR: qcombin Agatti directory not found! Clone it or pass --qcombin-dir <path>")

    qcombin_board_dir = os.path.join(qcombin_dir, "arduino-uno-q")
    if not os.path.isdir(qcombin_board_dir):
        sys.exit(f"[-] ERROR: Missing {qcombin_board_dir}")

    # Output directory
    if args.out_dir:
        out_dir = os.path.abspath(args.out_dir)
    elif args.desktop:
        out_dir = os.path.join(os.path.expanduser("~"), "Desktop/arduino-images")
    else:
        out_dir = os.path.join(product_out, "arduino-images")

    flash_dir = os.path.join(out_dir, "flash")
    os.makedirs(flash_dir, exist_ok=True)

    print(f"========================================================")
    print(f" Packaging LineageOS 24 Official Release Bundle")
    print(f" Target Device: Arduino Uno Q (Imola)")
    print(f" Top Dir:       {top_dir}")
    print(f" Product Out:   {product_out}")
    print(f" Qcombin Dir:   {qcombin_dir}")
    print(f" Output Dir:    {out_dir}")
    print(f" Format:        Official Arduino / Armbian Layout")
    print(f"========================================================")

    # Required Android artifacts
    kernel_path = os.path.join(product_out, "kernel")
    ramdisk_path = os.path.join(product_out, "ramdisk.img")
    dtb_path = os.path.join(product_out, "dtb.img")
    dtb_compiled = os.path.join(product_out, "obj/KERNEL_OBJ/arch/arm64/boot/dts/qcom/qrb2210-arduino-imola.dtb")
    if os.path.isfile(dtb_compiled):
        if not os.path.isfile(dtb_path) or os.path.getmtime(dtb_compiled) >= os.path.getmtime(dtb_path):
            shutil.copy2(dtb_compiled, dtb_path)
    super_path = os.path.join(product_out, "super.img")
    simg2img_bin = os.path.join(top_dir, "out/host/linux-x86/bin/simg2img")
    if not os.path.isfile(simg2img_bin):
        simg2img_bin = shutil.which("simg2img")

    for fpath in [kernel_path, ramdisk_path, dtb_path]:
        if not os.path.isfile(fpath):
            sys.exit(f"[-] ERROR: Missing required Android artifact: {fpath}")

    # 1. Copy Qualcomm Firmware binaries & programmer into flash_dir
    print("[*] Copying Qualcomm firmware & EDL programmer into flash/...")
    shutil.copy2(os.path.join(qcombin_dir, "prog_firehose_ddr.elf"), flash_dir)
    write_patch0(os.path.join(qcombin_board_dir, "patch0.xml"), os.path.join(flash_dir, "patch0.xml"))

    for item in os.listdir(qcombin_board_dir):
        ext = os.path.splitext(item)[1].lower()
        if ext in [".elf", ".mbn", ".bin"] and not item.startswith("gpt_main0") and not item.startswith("gpt_backup0"):
            shutil.copy2(os.path.join(qcombin_board_dir, item), flash_dir)
        elif item == "LICENSE":
            shutil.copy2(os.path.join(qcombin_board_dir, item), flash_dir)

    # Copy bootloader boot.img (from vendor proprietary/bootloader, or qcombin fallback)
    bootloader_candidates = [
        os.path.join(top_dir, "vendor/arduino/imola/proprietary/bootloader/boot.img"),
        os.path.join(qcombin_board_dir, "boot.img"),
    ]
    bootloader_src = None
    for cand in bootloader_candidates:
        if cand and os.path.isfile(cand):
            bootloader_src = os.path.abspath(cand)
            break

    if bootloader_src:
        print(f"[*] Copying bootloader boot.img from: {bootloader_src}")
        shutil.copy2(bootloader_src, os.path.join(flash_dir, "boot.img"))
    else:
        print("[-] WARNING: bootloader boot.img not found in vendor/arduino/imola/proprietary/bootloader/boot.img or qcombin!")

    # 2. Generate Android GPT partitions into flash_dir
    patch_gpt_tables(qcombin_board_dir, flash_dir)

    # 3. Copy rawprogram0.xml into flash_dir
    src_rawprogram = os.path.join(top_dir, "device/arduino/imola/tools/rawprogram0.xml")
    dst_rawprogram = os.path.join(flash_dir, "rawprogram0.xml")
    shutil.copy2(src_rawprogram, dst_rawprogram)

    # 4. Build disk-sdcard.img.esp (512MB boot partition) in package root
    esp_img_path = os.path.join(out_dir, "disk-sdcard.img.esp")
    build_efi_image(esp_img_path, kernel_path, ramdisk_path, dtb_path, args.cmdline)

    # 5. Process disk-sdcard.img.root (unsparsed super.img) in package root
    if not args.skip_super:
        dst_root = os.path.join(out_dir, "disk-sdcard.img.root")
        process_super_image(super_path, dst_root, simg2img_bin)

    # 6. Optionally archive package
    if args.archive and args.archive != "none":
        date_str = time.strftime("%Y%m%d")
        archive_name = f"{RELEASE_PREFIX}{date_str}.{args.archive}"
        archive_path = os.path.join(os.path.dirname(out_dir), archive_name)
        print(f"[*] Creating distribution archive: {archive_path}...")
        if args.archive == "tar.zst":
            cmd = ["tar", "-I", "zstd -T0", "-cf", archive_path, "-C", os.path.dirname(out_dir), os.path.basename(out_dir)]
            subprocess.run(cmd, check=True)
        elif args.archive == "tar.xz":
            cmd = ["tar", "-I", "xz -T0", "-cf", archive_path, "-C", os.path.dirname(out_dir), os.path.basename(out_dir)]
            subprocess.run(cmd, check=True)
        elif args.archive == "zip":
            shutil.make_archive(os.path.splitext(archive_path)[0], "zip", os.path.dirname(out_dir), os.path.basename(out_dir))
        print(f"[+] Archive ready: {archive_path}")

    print("")
    print("========================================================")
    print(" [SUCCESS] LineageOS 24 Image Package Ready!")
    print(f" Location: {out_dir}")
    print(" Package Layout:")
    print(f"   {os.path.basename(out_dir)}/")
    print("   ├── disk-sdcard.img.esp       (512MB EFI/boot partition)")
    print("   ├── disk-sdcard.img.root      (4096MB LineageOS 24 super.img)")
    print("   └── flash/                    (Qualcomm firmware, EDL programmer, XMLs)")
    print("")
    print(" Compatible Flashing Methods:")
    print("   1. Arduino Flasher (v0.5.4+):")
    print(f"      arduino-flasher-cli flash --board ventunoq {out_dir}")
    print("   2. Armbian Imager")
    print("   3. Native QDL (standalone):")
    print(f"      cd {flash_dir}")
    print("      qdl --storage emmc prog_firehose_ddr.elf rawprogram0.xml patch0.xml")
    print("========================================================")


if __name__ == "__main__":
    main()
