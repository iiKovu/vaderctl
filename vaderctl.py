#!/usr/bin/env python3
"""vaderctl - Flydigi Vader 4 Pro light control (2.4G dongle).

X-input mode (045e:028e): read and write, over raw USB (xpad is detached while it runs).
  Reading a profile in this mode also activates it, so the active one is re-read at the end.
  Writes only reach RAM; the save command (0x50 03) stores the active profile in flash.
D-input mode (04b4:2412): read only, the firmware refuses edits in this mode.
"""
import argparse
import ctypes
import errno
import fcntl
import glob
import os
import random
import select
import struct
import sys
import time

PKT = 10
CFG_LEN = 500
NPKT = CFG_LEN // PKT
MODES = {'flow': 1, 'breath': 2, 'gradient': 3, 'feedback': 4, 'solid': 5, 'off': 6}
MODE_NAMES = {1: 'flow', 2: 'breath', 3: 'gradient', 4: 'feedback', 5: 'solid', 6: 'off', 7: 'default'}
COLOR_LIMITS = {2: (1, 5), 3: (2, 5), 4: (1, 1), 5: (1, 1)}
BREATH_FEEDBACK_LEDS = (1, 2, 5)
FLOW_F4_STD = bytes.fromhex(
    '3232000064000032320000643200326400000074ff0074ff0074ff0074ff'
    '184c00004c1800006418004c4c00184c18000074ff0074ff0074ff0074ff'
    '0064000032320032323200326400003232000074ff0074ff0074ff0074ff'
    '6400003232000064000032320000643200320074ff0074ff0074ff0074ff'
    '4c1800184c00004c18004c1818004c4c00180074ff0074ff0074ff0074ff')
FLOW_F4_ACC = bytes.fromhex(
    'cc90287f39077f39077f39077f39076400000074ff0074ff0074ff0074ff'
    '7f3907cc90287f39077f39077f39074c18000074ff0074ff0074ff0074ff'
    '7f39077f3907cc90287f39077f39073232000074ff0074ff0074ff0074ff'
    '7f39077f39077f3907cc90287f39073200320074ff0074ff0074ff0074ff'
    '7f39077f39077f39077f3907cc90284c00180074ff0074ff0074ff0074ff')
STATE_DIR = os.path.join(os.environ.get('XDG_STATE_HOME', os.path.expanduser('~/.local/state')), 'vaderctl')
DEBUG = bool(os.environ.get('VADERCTL_DEBUG'))

USBDEVFS_BULK = 0xC0185502
USBDEVFS_CLAIMINTERFACE = 0x8004550F
USBDEVFS_RELEASEINTERFACE = 0x80045510
USBDEVFS_IOCTL = 0xC0105512
USBDEVFS_DISCONNECT = 0x5516
USBDEVFS_CONNECT = 0x5517


def dbg(tag, b):
    if DEBUG:
        print('%s %s' % (tag, bytes(b).hex(' ')), file=sys.stderr)


def sysread(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ''


class DInputLink:
    """hidraw vendor interface (usage page 0xFFA0); replies are normalized to SDK indexing (report id stripped)."""
    mode = 'd-input'
    lead = 0x05
    writable = False

    def __init__(self, path):
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)

    @staticmethod
    def find():
        for h in sorted(glob.glob('/sys/class/hidraw/hidraw*')):
            try:
                ue = open(h + '/device/uevent').read()
                desc = open(h + '/device/report_descriptor', 'rb').read()
            except OSError:
                continue
            if '000004B4:00002412' in ue and desc[:3] == b'\x06\xa0\xff':
                return '/dev/' + os.path.basename(h)

    def drain(self):
        while select.select([self.fd], [], [], 0)[0]:
            os.read(self.fd, 64)

    def send(self, cmd):
        b = bytes(cmd) + bytes(32 - len(cmd))
        dbg('tx', b)
        os.write(self.fd, b)

    def recv(self, timeout):
        if not select.select([self.fd], [], [], timeout)[0]:
            return None
        b = os.read(self.fd, 64)
        if b[:2] == b'\x04\xfe':
            return b''
        dbg('rx', b)
        return b[1:]

    def close(self):
        os.close(self.fd)


class XInputLink:
    """Xbox 360 mode: commands go as interrupt OUT transfers on interface 0, replies come on interrupt IN."""
    mode = 'x-input'
    lead = 0xA5
    writable = True

    def __init__(self, sysdev):
        bus, dev = int(sysread(sysdev + '/busnum')), int(sysread(sysdev + '/devnum'))
        self.ep_in = self.ep_out = None
        for ep in glob.glob(sysdev + ':1.0/ep_*'):
            if sysread(ep + '/type') != 'Interrupt':
                continue
            addr = int(sysread(ep + '/bEndpointAddress'), 16)
            if sysread(ep + '/direction') == 'in':
                self.ep_in = self.ep_in or addr
            else:
                self.ep_out = self.ep_out or addr
        if not (self.ep_in and self.ep_out):
            raise SystemExit('X-input interface has no interrupt endpoints.')
        node = '/dev/bus/usb/%03d/%03d' % (bus, dev)
        try:
            self.fd = os.open(node, os.O_RDWR)
        except PermissionError:
            raise SystemExit('No write access to %s (X-input mode needs the udev rule).' % node)
        self.buf = ctypes.create_string_buffer(64)
        self._usbioctl(USBDEVFS_DISCONNECT)
        fcntl.ioctl(self.fd, USBDEVFS_CLAIMINTERFACE, struct.pack('I', 0))

    @staticmethod
    def find():
        for d in sorted(glob.glob('/sys/bus/usb/devices/*')):
            if sysread(d + '/idVendor') == '045e' and sysread(d + '/idProduct') == '028e':
                return d

    def _usbioctl(self, code):
        try:
            fcntl.ioctl(self.fd, USBDEVFS_IOCTL, struct.pack('iiP', 0, code, 0))
        except OSError as e:
            if e.errno not in (errno.ENODATA, errno.EBUSY):
                raise

    def _xfer(self, ep, data, timeout_ms):
        if data:
            ctypes.memmove(self.buf, data, len(data))
        n = len(data) if data else 64
        arg = bytearray(struct.pack('IIIxxxxQ', ep, n, timeout_ms, ctypes.addressof(self.buf)))
        return fcntl.ioctl(self.fd, USBDEVFS_BULK, arg, True)

    def drain(self):
        for _ in range(64):
            if self.recv(0.005) is None:
                return

    def send(self, cmd):
        b = bytes(cmd) + bytes(15 - len(cmd))
        dbg('tx', b)
        self._xfer(self.ep_out, b, 500)

    def recv(self, timeout):
        try:
            n = self._xfer(self.ep_in, None, max(1, int(timeout * 1000)))
        except OSError as e:
            if e.errno == errno.ETIMEDOUT:
                return None
            raise
        b = self.buf.raw[:n]
        if n < 16 or b[14] not in (0xA5, 0x5A):
            return b''
        dbg('rx', b)
        return b

    def close(self):
        try:
            fcntl.ioctl(self.fd, USBDEVFS_RELEASEINTERFACE, struct.pack('I', 0))
        finally:
            self._usbioctl(USBDEVFS_CONNECT)
            os.close(self.fd)


class Vader:
    def __init__(self):
        x = XInputLink.find()
        if x:
            self.link = XInputLink(x)
        else:
            d = DInputLink.find()
            if not d:
                raise SystemExit('Vader dongle not found (X-input 045e:028e or D-input 04b4:2412).')
            self.link = DInputLink(d)
        self.x = self.link.mode == 'x-input'
        self.ack_at = 15 if self.x else 14

    def close(self):
        self.link.close()

    def _wait(self, ack, timeout, sub=None):
        end = time.time() + timeout
        while True:
            left = end - time.time()
            if left <= 0:
                return None
            b = self.link.recv(min(left, 0.05))
            if b and len(b) > self.ack_at + 1 and b[self.ack_at] == ack and sub in (None, b[self.ack_at + 1]):
                return b

    def command(self, body, ack, retries=3, timeout=0.5, sub=None):
        for _ in range(retries):
            self.link.drain()
            self.link.send([self.link.lead] + body)
            r = self._wait(ack, timeout, sub)
            if r:
                return r
        raise IOError('no reply to command 0x%02x (%s mode)' % (body[0], self.link.mode))

    def info(self):
        if self.x:
            r = self.command([0x10, 0x5A], 0x10)
            profile = self.command([0x20], 0x20)[16]
            return {'mode': 'x-input', 'device_id': r[16], 'profile': profile, 'battery': r[23] & 15,
                    'firmware': '%d.%d.%d.%d' % (r[22] >> 4, r[22] & 15, r[21] >> 4, r[21] & 15)}
        r = self.command([0xEC], 0xEC)
        return {'mode': 'd-input (read only)', 'device_id': r[2], 'profile': r[3],
                'firmware': '%d.%d.%d.%d' % (r[9] >> 4, r[9] & 15, r[8] >> 4, r[8] & 15)}

    def read_led(self, profile):
        cmd, ack, idx, off = ([0x26, profile], 0x27, 16, 17) if self.x else ([0xE5, profile], 0xE5, 2, 4)
        for _ in range(6):
            self.link.drain()
            self.link.send([self.link.lead] + cmd)
            pkts, end = {}, time.time() + 1.5
            while time.time() < end and len(pkts) < NPKT:
                b = self._wait(ack, end - time.time())
                if not b:
                    break
                pkts[b[idx]] = b[off:off + PKT]
            if all(i in pkts for i in range(NPKT)):
                return bytearray(b''.join(pkts[i] for i in range(NPKT)))
        raise IOError('incomplete LED config read (wireless dropouts?), try again')

    def write_led(self, profile, old, new):
        if not self.link.writable:
            raise SystemExit('The controller is in D-input (firmware update) mode and refuses light changes.\n'
                             'Switch it to X-input mode and run this again.')
        runs = []
        for i in range(NPKT):
            if old[i * PKT:(i + 1) * PKT] == new[i * PKT:(i + 1) * PKT]:
                continue
            if runs and runs[-1][-1] == i - 1:
                runs[-1].append(i)
            else:
                runs.append([i])
        for run in runs:
            self.command([0x28, run[0], len(run), 0xA0, profile], 0x28)
            for k, i in enumerate(run):
                self.command([0x29] + list(new[i * PKT:(i + 1) * PKT]) + [0xA0, k], 0x29)

    def save(self, profile):
        r = self.command([0x50, 0x02, profile], 0x50, sub=0x02)
        old = r[17] | r[18] << 8
        ver = random.choice([v for v in range(1, 0xFFFF) if v != old])
        self.command([0x50, 0x03, ver & 0xFF, ver >> 8], 0x50, sub=0x03, timeout=2.0)


def parse_color(s):
    s = s.lstrip('#')
    try:
        if len(s) != 6:
            raise ValueError
        return tuple(int(s[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        raise argparse.ArgumentTypeError('color must be RRGGBB')


def frame_off(led, frame):
    return 20 + led * 30 + frame * 3


def build(cfg, mode, colors, brightness, period, device_id):
    new = bytearray(cfg)
    if new[1] != 2:
        raise SystemExit('Unsupported LED data version %d.%d' % (new[1], new[0]))
    leds = new[7]
    if brightness is not None:
        new[6] = brightness
    if period is not None:
        new[5] = period
    new[2] = 1 if mode == 4 else 0
    new[8] = mode
    count = len(colors)
    new[4] = {1: 5, 2: count * 2 - 1, 3: count - 1, 4: count, 5: 0, 6: 0}[mode]
    if mode == 1:
        table = FLOW_F4_ACC if device_id == 91 else FLOW_F4_STD
        if device_id == 91:
            new[4] = 4
        for led in range(min(leds, 5)):
            for f in range(10):
                o, t = frame_off(led, f), (led * 10 + f) * 3
                new[o:o + 3] = table[t:t + 3]
        return new
    for led in range(leds):
        dim = mode in (2, 4) and led > 0
        for f in range(10):
            if mode in (2, 4) and led + 1 not in BREATH_FEEDBACK_LEDS:
                c = (0, 0, 0)
            elif mode == 2:
                c = colors[f // 2] if f % 2 == 0 and f // 2 < count else (0, 0, 0)
            elif mode == 5:
                c = colors[0]
            else:
                c = colors[f] if f < count else (0, 0, 0)
            if dim:
                c = tuple(int(v * 0.8) for v in c)
            o = frame_off(led, f)
            new[o:o + 3] = bytes(c)
    return new


def summary(cfg):
    colors = []
    for f in range(cfg[3], cfg[4] + 1):
        c = cfg[frame_off(0, f):frame_off(0, f) + 3].hex()
        if c != '000000' and c not in colors:
            colors.append(c)
    return '%-8s brightness %-3d time %-3d %s' % (MODE_NAMES.get(cfg[8], '?'), cfg[6], cfg[5], ' '.join(colors))


def describe(cfg):
    print('light mode %s (%d)' % (MODE_NAMES.get(cfg[8], '?'), cfg[8]))
    print('brightness %d' % cfg[6])
    print('cycle time %d' % cfg[5])
    print('frames     %d-%d' % (cfg[3], cfg[4]))
    for led in range(cfg[7]):
        frames = [cfg[frame_off(led, f):frame_off(led, f) + 3].hex() for f in range(cfg[3], cfg[4] + 1)]
        print('led %d      %s' % (led + 1, ' '.join(frames)))


def main():
    p = argparse.ArgumentParser(prog='vaderctl', description='Flydigi Vader 4 Pro light control')
    p.add_argument('-p', '--profile', type=int, help='onboard profile 0-3 (default: active one)')
    sub = p.add_subparsers(dest='cmd', required=True, metavar='command')
    sub.add_parser('info', help='mode, firmware, active profile')
    s = sub.add_parser('show', help='current light settings')
    s.add_argument('-a', '--all', action='store_true', help='one line per profile')
    for name, hlp in (('solid', 'one static color'), ('breath', 'breathing, 1-5 colors'),
                      ('gradient', 'color cycle, 2-5 colors'), ('feedback', 'light on button press, 1 color')):
        s = sub.add_parser(name, help=hlp)
        s.add_argument('colors', nargs='+', type=parse_color, metavar='RRGGBB')
        s.add_argument('-b', '--brightness', type=int, help='0-100')
        s.add_argument('-t', '--time', type=int, help='cycle time 1-100')
    for name, hlp in (('flow', 'Flydigi rainbow flow'), ('off', 'lights off')):
        s = sub.add_parser(name, help=hlp)
        s.add_argument('-b', '--brightness', type=int, help='0-100')
        s.add_argument('-t', '--time', type=int, help='cycle time 1-100')
    s = sub.add_parser('brightness', help='change brightness only')
    s.add_argument('value', type=int)
    s = sub.add_parser('backup', help='save raw light config to a file')
    s.add_argument('file')
    s = sub.add_parser('restore', help='write a saved light config back')
    s.add_argument('file')
    a = p.parse_args()

    for val, lo, hi, name in ((getattr(a, 'brightness', None), 0, 100, 'brightness'),
                              (getattr(a, 'value', None), 0, 100, 'brightness'),
                              (getattr(a, 'time', None), 1, 100, 'cycle time')):
        if val is not None and not lo <= val <= hi:
            p.error('%s must be %d-%d' % (name, lo, hi))
    mode = MODES.get(a.cmd)
    colors = getattr(a, 'colors', [])
    if mode in COLOR_LIMITS and not COLOR_LIMITS[mode][0] <= len(colors) <= COLOR_LIMITS[mode][1]:
        p.error('%s takes %d-%d colors' % (a.cmd, *COLOR_LIMITS[mode]))
    restore = None
    if a.cmd == 'restore':
        restore = bytearray(open(a.file, 'rb').read())
        if len(restore) != CFG_LEN or restore[1] != 2:
            p.error('not a Vader light backup')

    active = profile = None
    v = Vader()
    try:
        info = v.info()
        if a.cmd == 'info':
            for k, val in info.items():
                print('%-10s %s' % (k, val))
            return
        active = info['profile']
        profile = active if a.profile is None else a.profile
        if a.cmd == 'show' and a.all:
            print('mode       %s' % info['mode'])
            for profile in range(4):
                print('%s %d  %s' % ('*' if profile == active else ' ', profile, summary(v.read_led(profile))))
            return
        cfg = v.read_led(profile)
        if a.cmd == 'show':
            print('mode       %s' % info['mode'])
            print('profile    %d' % profile)
            describe(cfg)
            return
        if a.cmd == 'backup':
            with open(a.file, 'wb') as f:
                f.write(cfg)
            print('saved profile %d lights to %s' % (profile, a.file))
            return
        if restore is not None:
            new = restore
        elif a.cmd == 'brightness':
            new = bytearray(cfg)
            new[6] = a.value
        else:
            new = build(cfg, mode, colors, a.brightness, a.time, info['device_id'])
        if new == cfg:
            print('profile %d already set' % profile)
            return
        if not v.link.writable:
            v.write_led(profile, cfg, new)
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(os.path.join(STATE_DIR, 'profile%d-previous.bin' % profile), 'wb') as f:
            f.write(cfg)
        v.write_led(profile, cfg, new)
        if v.read_led(profile) != new:
            raise SystemExit('write finished but read-back differs; previous config saved in %s' % STATE_DIR)
        v.save(profile)
        print('profile %d lights updated' % profile)
    finally:
        if v.x and profile is not None and profile != active:
            v.read_led(active)
        v.close()


if __name__ == '__main__':
    main()
