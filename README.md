# vaderctl

Change the lights of the Flydigi Vader 4 Pro on Linux.

Flydigi's Space Station can't configure the controller under Wine, so I worked out the protocol and
wrote this. It talks to the controller through the 2.4G dongle and only does lights for now.

## Install

You only need Python 3, no extra packages.

```sh
git clone https://github.com/iiKovu/vaderctl.git
ln -s "$PWD/vaderctl/vaderctl.py" ~/.local/bin/vaderctl
```

To use it without root, put this in `/etc/udev/rules.d/60-flydigi-controller.rules`:

```
KERNEL=="hidraw*", ATTRS{idVendor}=="04b4", ATTRS{idProduct}=="2412", MODE="0660", TAG+="uaccess"
SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="045e", ATTR{idProduct}=="028e", TAG+="uaccess"
```

Then run `sudo udevadm control --reload && sudo udevadm trigger` and replug the dongle.

## Use

```sh
vaderctl info                         # mode, firmware, active profile
vaderctl show -a                      # lights of every profile
vaderctl solid ff0000 -b 50           # one color, 50% brightness
vaderctl breath ff0000 0000ff -t 40   # 1-5 colors
vaderctl gradient ff0000 00ff00       # 2-5 colors
vaderctl feedback ffffff              # lights up when you press a button
vaderctl flow                         # rainbow
vaderctl off
vaderctl -p 2 brightness 30           # another profile (0-3)
vaderctl backup lights.bin
vaderctl restore lights.bin
```

The controller has to be in X-input mode. In D-input it can only read, the firmware refuses changes.
It stops working as a gamepad for a moment while a command runs.

Before every change it saves the old lights in `~/.local/state/vaderctl/`, and you can put them back
with `restore`.

I only have a Vader 4 Pro with firmware 6.9.3.3, so that's all I've tested. What I know about the
protocol is in [PROTOCOL.md](PROTOCOL.md).

## License

GPL-2.0-or-later. Not affiliated with Flydigi.
