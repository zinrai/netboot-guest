# netboot-guest

A disposable QEMU guest that network-boots on a bridge over UEFI HTTP Boot,
then boots from disk on another bridge, and is destroyed. Use it in place of
a real bare-metal machine to exercise a netboot setup.

It is the network boot client, not a server: point it at a bridge whose DHCP
server answers UEFI HTTP Boot, and it boots from there.

## Why a VM

A netboot install needs a real machine: firmware, network boot, a disk to
partition. A container cannot do that, so the machine is a QEMU guest that
`netboot-guest` drives through its lifecycle.

## Requirements

```bash
$ sudo apt install qemu-system-x86 qemu-utils ovmf
```

- Run as root: creating tap devices needs it. `/dev/kvm` is used for hardware
  acceleration when present, and is not required (the guest falls back to
  software emulation, which is slower).
- `ovmf` is the guest's UEFI firmware. The guest's NIC carries no option ROM,
  so the firmware's own HTTP Boot does the network boot, as on a server: the
  DHCP server must answer a `HTTPClient` vendor class with the URL of an EFI
  binary. The firmware's PXE is off, and so is Secure Boot.
- A host bridge to attach to, for example one created with
  [netshed](https://github.com/zinrai/netshed).

## Usage

Three subcommands. Run `netboot-guest.py <subcommand> --help` for the flags.

Network-boot on a bridge and wait for the install to finish:

```bash
$ sudo ./netboot-guest.py install --mac 52:54:00:12:34:56 --disk ./guest.qcow2 --bridge prov0
```

Boot the installed disk on a bridge:

```bash
$ sudo ./netboot-guest.py up --mac 52:54:00:12:34:56 --disk ./guest.qcow2 --bridge svc0
```

Tear down (remove the tap and delete the disk):

```bash
$ sudo ./netboot-guest.py delete --mac 52:54:00:12:34:56 --disk ./guest.qcow2
```

`--mac`, `--disk`, and `--bridge` are required: they are the guest's identity,
the disk it creates or destroys, and the network it attaches to. A wrong silent
default for any of them causes action at a distance (a MAC collision, the wrong
file wiped, the wrong network), so they are never defaulted. Everything else
(memory, cpus, disk size) has a default.

## Behavior

Details the `--help` output cannot convey:

**install** creates the disk if it does not exist, network-boots the guest, and
waits for it to power off. A finished install powers the machine off, so
`install` returns 0 once that happens. It runs in the foreground. Interrupt it
(Ctrl-C) if the install hangs. A reinstall reuses the disk, as on a physical
machine; the guest's discards reach the qcow2, so the file shrinks back to
what the new install writes instead of growing with every install.

**up** boots the installed disk. The installed system does not power itself off,
so `up` runs in the foreground until the guest powers off or you interrupt it.
Its purpose is to show the guest coming up on a different network.

**Firmware variables** start from the firmware's defaults on every run and
are not kept. `up` therefore boots the disk through the boot loader at the
removable-media path (`\EFI\BOOT\BOOTX64.EFI`), not through the boot entry
the installer wrote.

**Serial output** goes to stdout: the guest console, and the firmware, iPXE, and
bootloader before it. Redirect stdout to capture a log, for example
`... install --disk ./guest.qcow2 --bridge prov0 > install.log`.

## Non-goals

- Not a netboot, DHCP, or TFTP server. It consumes netboot but does not serve
  it.
- No libvirt. It runs `qemu-system-x86_64` and manages one tap directly.
- One NIC, one disk, UEFI boot. It is a netboot test subject, not a general VM
  manager.

## License

This project is licensed under the [MIT License](./LICENSE).
