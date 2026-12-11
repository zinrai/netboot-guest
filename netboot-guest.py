#!/usr/bin/env python3
import argparse
import json
import os
import socket
import subprocess
import sys
import time

# OVMF as Debian's ovmf package installs it. The 4M build without the .ms or
# .secboot suffix: Secure Boot off, so an unsigned boot loader runs.
FIRMWARE_CODE = "/usr/share/OVMF/OVMF_CODE_4M.fd"
FIRMWARE_VARS_TEMPLATE = "/usr/share/OVMF/OVMF_VARS_4M.fd"


def require_root():
    if os.geteuid() != 0:
        print("error: this tool requires root; run with sudo", file=sys.stderr)
        sys.exit(1)


def port_macs(mac, nics):
    # Consecutive from the guest's MAC, as the ports of one card are numbered.
    # Within the last octet, not carried into the next: a guest's ports then
    # stay under the prefix its MAC was given with.
    prefix, last = mac.rsplit(":", 1)
    first = int(last, 16)
    if first + nics > 0x100:
        print(
            "error: %d ports from %s run past the last octet" % (nics, mac),
            file=sys.stderr,
        )
        sys.exit(1)
    macs = []
    for i in range(nics):
        macs.append("%s:%02x" % (prefix, first + i))
    return macs


def tap_prefix(mac):
    return "ng" + mac.replace(":", "").lower()


# A port plugged into nothing, as --nic names it.
UNPLUGGED = "none"

# Interface names cap at 15 characters: "ng" + 12 hex + one digit = 15, which
# is what bounds a guest to ten ports.
MAX_PORTS = 10


def tap_name(mac, port):
    # Derived from the guest's MAC and the port's number: stable, and unique
    # per guest as the MAC is.
    return "%s%d" % (tap_prefix(mac), port)


def plugged_ports(nics):
    # (port number, bridge) of every port that has a cable.
    ports = []
    for i in range(len(nics)):
        if nics[i] != UNPLUGGED:
            ports.append((i, nics[i]))
    return ports


def existing_taps(mac):
    # What is there, not what a port count says: delete takes no count, and a
    # guest stopped uncleanly may have been started with any.
    taps = []
    for name in sorted(os.listdir("/sys/class/net")):
        if name.startswith(tap_prefix(mac)):
            taps.append(name)
    return taps


def accel():
    # Hardware acceleration when /dev/kvm is present, else software emulation, so
    # the guest runs anywhere without the caller thinking about acceleration.
    if os.path.exists("/dev/kvm"):
        return "kvm"
    return "tcg"


def ensure_disk(path, size):
    if not os.path.exists(path):
        subprocess.run(["qemu-img", "create", "-f", "qcow2", path, size], check=True)


def taps_up(mac, nics):
    for port, bridge in plugged_ports(nics):
        tap = tap_name(mac, port)
        subprocess.run(["ip", "tuntap", "add", "dev", tap, "mode", "tap"], check=False)
        subprocess.run(["ip", "link", "set", tap, "master", bridge], check=True)
        subprocess.run(["ip", "link", "set", tap, "up"], check=True)


def taps_down(taps):
    for tap in taps:
        subprocess.run(["ip", "link", "del", tap], check=False)


def cleanup(mac):
    taps_down(existing_taps(mac))
    if os.path.exists(qmp_path(mac)):
        os.remove(qmp_path(mac))


def qemu_command(args, boot):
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
    ]

    # One device per port, in order: QEMU gives them consecutive PCI slots
    # after the disk's, the same ones on every run. Only the first port is a
    # boot device, as one port of a server is set to network-boot.
    macs = port_macs(args.mac, len(args.nic))
    for i in range(len(args.nic)):
        # romfile= empty, not QEMU's option ROM: that ROM is iPXE, and with
        # it the guest would network-boot through iPXE from the start, which
        # a server's NIC does not. Without it the firmware's own HTTP Boot
        # runs, as on a server.
        device = "virtio-net-pci,id=%s,mac=%s,romfile=" % (nic_id(i), macs[i])
        if i == 0:
            device += nic_bootindex
        if args.nic[i] == UNPLUGGED:
            # No netdev. The guest still sees a link on a device without
            # one; unplug() takes the link down.
            command += ["-device", device]
            continue
        command += [
            "-netdev",
            "tap,id=n%d,ifname=%s,script=no,downscript=no"
            % (i, tap_name(args.mac, i)),
            "-device",
            device + ",netdev=n%d" % i,
        ]

    if UNPLUGGED in args.nic:
        # Started stopped, with a control socket: the links of the unplugged
        # ports go down before the guest runs its first instruction.
        command += ["-S", "-qmp", "unix:%s,server=on,wait=off" % qmp_path(args.mac)]

    # -nographic sends the guest serial console, and the firmware, iPXE, and
    # bootloader output, to stdout. Redirect stdout to capture a log.
    command.append("-nographic")

    return command


def nic_id(port):
    return "nic%d" % port


def qmp_path(mac):
    return "/run/%s.qmp" % tap_prefix(mac)


def qmp_connect(path):
    # QEMU creates the socket a moment after it starts.
    for _ in range(50):
        try:
            conn = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            conn.connect(path)
            return conn
        except OSError:
            conn.close()
            time.sleep(0.1)
    print("error: no QEMU control socket at %s" % path, file=sys.stderr)
    sys.exit(1)


def qmp_run(stream, command, arguments):
    request = {"execute": command}
    if arguments:
        request["arguments"] = arguments
    stream.write(json.dumps(request) + "\n")
    stream.flush()
    # Events arrive on the same stream: read on to the answer.
    while True:
        reply = json.loads(stream.readline())
        if "error" in reply:
            print("error: QEMU: %s" % reply["error"], file=sys.stderr)
            sys.exit(1)
        if "return" in reply:
            return


def unplug(mac, nics):
    # QEMU has no option for a NIC that starts with its link down: the link
    # is taken down over the control socket, then the stopped guest is let
    # run.
    conn = qmp_connect(qmp_path(mac))
    stream = conn.makefile("rw")
    stream.readline()
    qmp_run(stream, "qmp_capabilities", None)
    for i in range(len(nics)):
        if nics[i] == UNPLUGGED:
            qmp_run(stream, "set_link", {"name": nic_id(i), "up": False})
    qmp_run(stream, "cont", None)
    conn.close()


def run_qemu(args, boot):
    # Runs in the foreground until the guest powers off. Interrupt (Ctrl-C) to
    # stop a hung run. The caller's finally still removes the taps.
    proc = subprocess.Popen(qemu_command(args, boot))
    if UNPLUGGED in args.nic:
        unplug(args.mac, args.nic)
    proc.wait()
    return proc.returncode


def cmd_install(args):
    require_root()
    ensure_disk(args.disk, args.disk_size)
    taps_up(args.mac, args.nic)
    try:
        return run_qemu(args, "net")
    finally:
        cleanup(args.mac)


def cmd_up(args):
    require_root()
    if not os.path.exists(args.disk):
        print(
            "error: disk %s does not exist; run install first" % args.disk,
            file=sys.stderr,
        )
        return 1
    taps_up(args.mac, args.nic)
    try:
        return run_qemu(args, "disk")
    finally:
        cleanup(args.mac)


def cmd_delete(args):
    require_root()
    cleanup(args.mac)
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
        "--nic",
        required=True,
        action="append",
        metavar="BRIDGE",
        help="one NIC port on this host bridge, or '%s' for a port with no "
        "cable; repeat for more ports (MACs count up from --mac)" % UNPLUGGED,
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

    if args.command != "delete" and len(args.nic) > MAX_PORTS:
        print("error: at most %d --nic" % MAX_PORTS, file=sys.stderr)
        return 1

    if args.command == "install":
        return cmd_install(args)
    if args.command == "up":
        return cmd_up(args)
    if args.command == "delete":
        return cmd_delete(args)

    return 1


if __name__ == "__main__":
    sys.exit(main())
