#!/usr/bin/env python3
import argparse
import os
import subprocess
import sys

# OVMF as Debian's ovmf package installs it. The 4M build without the .ms or
# .secboot suffix: Secure Boot off, so an unsigned boot loader runs.
FIRMWARE_CODE = "/usr/share/OVMF/OVMF_CODE_4M.fd"
FIRMWARE_VARS_TEMPLATE = "/usr/share/OVMF/OVMF_VARS_4M.fd"


def require_root():
    if os.geteuid() != 0:
        print("error: this tool requires root; run with sudo", file=sys.stderr)
        sys.exit(1)


def tap_name(mac):
    # Derived from the MAC: stable and collision-free per guest (the MAC is
    # unique). Interface names cap at 15 characters: "ng" + 12 hex = 14.
    return "ng" + mac.replace(":", "")


def accel():
    # Hardware acceleration when /dev/kvm is present, else software emulation, so
    # the guest runs anywhere without the caller thinking about acceleration.
    if os.path.exists("/dev/kvm"):
        return "kvm"
    return "tcg"


def ensure_disk(path, size):
    if not os.path.exists(path):
        subprocess.run(["qemu-img", "create", "-f", "qcow2", path, size], check=True)


def tap_up(tap, bridge):
    subprocess.run(["ip", "tuntap", "add", "dev", tap, "mode", "tap"], check=False)
    subprocess.run(["ip", "link", "set", tap, "master", bridge], check=True)
    subprocess.run(["ip", "link", "set", tap, "up"], check=True)


def tap_down(tap):
    subprocess.run(["ip", "link", "del", tap], check=False)


def qemu_command(args, tap, boot):
    # boot is "net" or "disk". Bootindex orders the boot devices. A network
    # boot keeps the disk as the second one, not the NIC alone: the firmware
    # drops a device without a bootindex from its boot order, and a network
    # boot that finds nothing to install would have no disk to fall back to.
    nic_bootindex = ""
    disk_bootindex = ",bootindex=0"
    if boot == "net":
        nic_bootindex = ",bootindex=0"
        disk_bootindex = ",bootindex=1"

    command = [
        "qemu-system-x86_64",
        "-accel",
        accel(),
        # max exposes all host/emulatable CPU features ,
        # so the guest is a realistic bare-metal CPU and modern OSes that require it
        "-cpu",
        "max",
        "-machine",
        "q35",
        "-drive",
        "if=pflash,format=raw,unit=0,readonly=on,file=%s" % FIRMWARE_CODE,
        "-drive",
        # snapshot=on, not a copy kept per guest: the firmware needs its
        # variables writable, and nothing in them has to outlive the run. An
        # installed disk boots without the boot entry its installer wrote.
        "if=pflash,format=raw,unit=1,snapshot=on,file=%s" % FIRMWARE_VARS_TEMPLATE,
        # The firmware's PXE is off, as in a server's setup where HTTP Boot
        # is the network boot: left on, PXE runs first and the firmware
        # waits for it to time out before it tries HTTP Boot.
        "-fw_cfg",
        "name=opt/org.tianocore/IPv4PXESupport,string=n",
        "-fw_cfg",
        "name=opt/org.tianocore/IPv6PXESupport,string=n",
        "-m",
        str(args.memory),
        "-smp",
        str(args.cpus),
        "-drive",
        # discard=unmap, not the default ignore: a reinstall reuses the disk,
        # and the installer's mkfs discards the old install's blocks. Ignored,
        # those blocks stay allocated and the qcow2 grows to its full size.
        "file=%s,if=none,id=disk0,format=qcow2,discard=unmap" % args.disk,
        "-device",
        "virtio-blk-pci,drive=disk0" + disk_bootindex,
        "-netdev",
        "tap,id=n0,ifname=%s,script=no,downscript=no" % tap,
        "-device",
        # romfile= empty, not QEMU's option ROM: that ROM is iPXE, and with
        # it the guest would network-boot through iPXE from the start, which
        # a server's NIC does not. Without it the firmware's own HTTP Boot
        # runs, as on a server.
        "virtio-net-pci,netdev=n0,mac=%s,romfile=%s" % (args.mac, nic_bootindex),
    ]

    # -nographic sends the guest serial console, and the firmware, iPXE, and
    # bootloader output, to stdout. Redirect stdout to capture a log.
    command.append("-nographic")

    return command


def run_qemu(command):
    # Runs in the foreground until the guest powers off. Interrupt (Ctrl-C) to
    # stop a hung run. The caller's finally still removes the tap.
    proc = subprocess.Popen(command)
    proc.wait()
    return proc.returncode


def cmd_install(args):
    require_root()
    ensure_disk(args.disk, args.disk_size)
    tap = tap_name(args.mac)
    tap_up(tap, args.bridge)
    try:
        return run_qemu(qemu_command(args, tap, "net"))
    finally:
        tap_down(tap)


def cmd_up(args):
    require_root()
    if not os.path.exists(args.disk):
        print(
            "error: disk %s does not exist; run install first" % args.disk,
            file=sys.stderr,
        )
        return 1
    tap = tap_name(args.mac)
    tap_up(tap, args.bridge)
    try:
        return run_qemu(qemu_command(args, tap, "disk"))
    finally:
        tap_down(tap)


def cmd_delete(args):
    require_root()
    tap_down(tap_name(args.mac))
    if os.path.exists(args.disk):
        os.remove(args.disk)
        print("removed %s" % args.disk)
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        prog="netboot-guest",
        description="Disposable QEMU guest for netboot provisioning verification.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    ident = argparse.ArgumentParser(add_help=False)
    ident.add_argument(
        "--mac",
        required=True,
        help="guest MAC address (the identity the external register step must match)",
    )
    ident.add_argument("--disk", required=True, metavar="PATH", help="qcow2 disk path")

    runtime = argparse.ArgumentParser(add_help=False)
    runtime.add_argument(
        "--bridge", required=True, help="host bridge to attach the guest to"
    )
    runtime.add_argument("--memory", type=int, default=2048, metavar="MB")
    runtime.add_argument("--cpus", type=int, default=2)

    install = sub.add_parser(
        "install",
        parents=[ident, runtime],
        help="net-boot on the bridge and wait for poweroff (provision)",
    )
    install.add_argument(
        "--disk-size", default="20G", help="disk size when the disk is created"
    )

    sub.add_parser(
        "up",
        parents=[ident, runtime],
        help="boot the installed disk on the bridge",
    )

    sub.add_parser(
        "delete",
        parents=[ident],
        help="remove the tap and delete the disk",
    )

    return parser


def main():
    args = build_parser().parse_args()

    if args.command == "install":
        return cmd_install(args)
    if args.command == "up":
        return cmd_up(args)
    if args.command == "delete":
        return cmd_delete(args)

    return 1


if __name__ == "__main__":
    sys.exit(main())
