# Serial console

How to reach a headless edge server over a serial cable when the network is down, and how to check
that the cable and the port work. The deploy script can set up the server side
(`SERIAL_CONSOLE=true`, see the README); this page is the background and the fault finding.

## What you get

- Kernel and boot messages on the cable (`console=ttyS0,115200n8`).
- The GRUB menu on the cable, so a kernel can be chosen from the other computer.
- A login prompt on the cable (`serial-getty@ttyS0`).

BIOS or firmware screens are not part of this: that is a BIOS setting called "Console
Redirection" on some machines.

## Hardware

1. The server needs a **built-in serial port**, a 9-pin male DB9 on the back (a COM port, a 16550
   UART at I/O 0x3f8). `ls /dev/ttyS*` lists many nodes that are empty slots; only a port the
   kernel found counts: `grep -v unknown /proc/tty/driver/serial` (as root) shows it, and so does
   `dmesg | grep ttyS` (`ttyS0 at I/O 0x3f8 ... is a 16550A`). The deploy script uses the same
   test. A USB serial adapter on the server is not used by this feature.
2. The other computer needs a **USB to RS-232 adapter** (a real RS-232 one with an FTDI or similar
   chip, not a 3.3 V/5 V TTL board; TTL cannot read the +-12 V levels of a COM port).
3. **Which cable?** It depends on the adapter's DB9 end. Check its pinout (pin 2 and 3):
   - A **female** DB9 with TXD on pin 2 and RXD on pin 3 is wired like a modem (DCE): plug it
     **straight** into the server's male port. A null-modem cable or adapter would cross it the wrong
     way.
   - A **male** DB9 with RXD on pin 2 and TXD on pin 3 is wired like a PC (DTE): it needs a
     **null-modem** (crossed) cable or adapter.
   - If nothing shows up, try the other arrangement. It costs nothing.

## Setting up the server

```bash
sudo SERIAL_CONSOLE=true ./deploy-edge-server.sh     # or answer yes when the deploy asks
sudo reboot                                          # for the kernel console and the GRUB menu
```

What the deploy writes, and how to undo it by hand if you need to:

| File | Purpose |
|---|---|
| `/etc/default/grub.d/90-edge-serial.cfg` | `GRUB_CMDLINE_LINUX` gets `console=tty0 console=ttyS0,115200n8`; `GRUB_TERMINAL="console serial"`; `GRUB_SERIAL_COMMAND`; the menu shown for `SERIAL_GRUB_TIMEOUT` seconds. Then `update-grub`. |
| `/etc/systemd/system/serial-getty@ttyS0.service.d/edge-serial.conf` | The login prompt at a fixed speed. |

Both carry the line `# managed by deploy-edge-server.sh (host protection)`; `SERIAL_CONSOLE=false`
removes only files that have it. On a machine where `/etc/default/grub` was edited by hand for the
same purpose, remove those lines first so the options are not given twice.

The login prompt gets a fixed speed on purpose. Until the next reboot the kernel leaves a port that
was not a console at 9600 baud, and a getty that keeps "whatever it is now" would then talk 9600 to
a terminal set to 115200. The other end sees only `0x00` bytes when speeds differ.

## Listening from the other computer

```bash
sudo picocom -b 115200 /dev/ttyUSB0      # Ctrl-A Ctrl-X leaves; or: sudo screen /dev/ttyUSB0 115200
```

Non-interactive capture of a whole boot, for a log (one reader only: a second `cat` on the same
port splits the bytes between them):

```bash
sudo stty -F /dev/ttyUSB0 115200 raw -echo cs8 -cstopb -parenb -crtscts clocal
sudo timeout 600 cat /dev/ttyUSB0 > boot.log &
```

If you scripted the capture with `pkill -f "cat /dev/ttyUSB0"`, remember that the pattern also
matches the shell running that very command line and kills it; use the process id instead.

## Fault finding

| What you see | Meaning |
|---|---|
| Nothing at all | The wrong cable type (see above), the wrong port, or the port is disabled in the BIOS. On the server `grep -v unknown /proc/tty/driver/serial` shows `tx:` counting up when it sends. |
| Rows of `0x00` bytes or garbage | Speed mismatch. Try 9600 on the other end; the server's port is at 9600 until its next reboot unless the login prompt drop-in is installed. |
| Output but your typing is ignored | One direction works. Check `rx:` on the server; usually a one-sided cable or a flow-control setting: use `-crtscts` (no hardware flow control) on both ends. |
| Boot messages but no GRUB menu | `GRUB_TIMEOUT_STYLE=hidden` or `GRUB_TIMEOUT=0` is still in effect (`SERIAL_GRUB_TIMEOUT=0` leaves it alone), or `update-grub` was not run. |
| Test the adapter alone | Unplug it from the server and short DB9 pins 2 and 3 with a paperclip; what you type should echo back. |

## Raspberry Pi and other machines without GRUB

The deploy installs only the login prompt there. The kernel console is a word in the boot command
line: on Raspberry Pi OS add `console=serial0,115200` to `/boot/firmware/cmdline.txt` (older images:
`/boot/cmdline.txt`) and enable the serial port in `raspi-config` (Interface options, Serial Port:
login shell no, hardware port yes, or `enable_uart=1` in `config.txt`). A Pi's GPIO header is 3.3 V
TTL: use a 3.3 V USB-serial adapter (never RS-232 levels) on pins 8/10/6 (TXD, RXD, GND), crossed:
adapter RX to Pi TX. This part is not done by the deploy script.

## Tested

On an Intel desktop-class mini PC (Ubuntu 26.04, GRUB 2.14) with a female-DB9 FTDI adapter
plugged straight into the COM port: the kernel console, GRUB menu and login prompt were checked
end to end over the cable from another computer (two full reboots, with the same options written by
hand). The deploy step `install_serial_console` was then run on that machine: it produced the same
`grub.cfg` serial and `console=` lines and a getty at 115200 that was active at once; a reboot after
that exact run was not repeated. The unit tests (`tests/test_serial_console.py`) use stubs. The
Raspberry Pi steps above are from the documentation, not tried here.
