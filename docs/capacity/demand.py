#!/usr/bin/env python3
"""Compute a station's demand from radiod's own sizing rules, before any machine enters.

Reads a channel list (JSON from ka9q-python's discover_channels: ssrc, preset, rate, freq,
dest, enc) and prints, per client and in total: samples, bytes and packets a second, bits on
the wire, and the inverse-FFT arithmetic radiod spends on the channels.

The rules come from ka9q-radio 5766ec5c:
  - src/radio.c: L = Fs * blocktime, M = L / (overlap - 1) + 1, N = L + M - 1 (real forward FFT)
  - a channel at output rate R takes N * R / Fs bins, so an inverse complex FFT of that size
    each block
  - src/audio.c: BYTES_PER_PKT = 1440 payload bytes a packet; F32 IQ = 8 bytes a frame,
    F32 real (usb) = 4
Headers: RTP 12 + UDP 8 + IP 20 + Ethernet 18, plus 20 of preamble and gap on the wire.
FFT arithmetic uses the textbook counts (2.5 N log2 N real, 5 N log2 N complex); a library
does about that, and the machine cards turn it into instructions and time.

Usage: demand.py channels.json [labels.json]
labels.json maps a multicast group to a client name; without it the group prints.
B4's list of 2026-12-19 and its labels sit beside this file.
"""
import collections, json, math, sys

FS, BLOCKTIME, OVERLAP = 129.6e6, 0.020, 5
L = round(FS * BLOCKTIME)
M = L // (OVERLAP - 1) + 1
N = L + M - 1
BLOCKS = 1 / BLOCKTIME
BYTES_PER_PKT = 1440
WIRE_PER_PKT = 12 + 8 + 20 + 18 + 20


def real_fft_flops(n):
    return 2.5 * n * math.log2(n)


def complex_fft_flops(n):
    return 5 * n * math.log2(n) if n > 1 else 0


def bytes_per_frame(ch):
    return 8 if ch['preset'] == 'iq' else 4      # every stream we run sends F32


def main(argv):
    with open(argv[1]) as fh:
        channels = json.load(fh)
    labels = {}
    if len(argv) > 2:
        with open(argv[2]) as fh:
            labels = json.load(fh)
    fwd = real_fft_flops(N) * BLOCKS
    print(f'receiver: {FS/1e6:g} MS/s in, {2*FS/1e6:.0f} MB/s over USB; '
          f'forward FFT N = {N:,} every {BLOCKTIME*1e3:g} ms = {fwd/1e9:.2f} Gflop/s')
    groups = collections.defaultdict(list)
    for ch in channels:
        groups[labels.get(ch['dest'], ch['dest'])].append(ch)
    rows, total = [], collections.Counter()
    for name, chs in groups.items():
        r = dict(n=len(chs),
                 sps=sum(c['rate'] for c in chs),
                 payload=sum(c['rate'] * bytes_per_frame(c) for c in chs),
                 pkts=sum(math.ceil(c['rate'] * BLOCKTIME * bytes_per_frame(c) / BYTES_PER_PKT) * BLOCKS
                          for c in chs),
                 inv=sum(complex_fft_flops(round(N * c['rate'] / FS)) * BLOCKS for c in chs))
        r['wire'] = r['payload'] + r['pkts'] * WIRE_PER_PKT
        rows.append((name, r))
        total.update(r)
    rows.sort(key=lambda nr: -nr[1]['wire'])
    print(f"{'client':16}{'channels':>9}{'kS/s':>8}{'MB/s':>7}{'packets/s':>10}{'Mb/s wire':>10}{'inverse FFT Mflop/s':>20}")
    for name, r in rows + [('total', total)]:
        print(f"{name:16}{r['n']:9}{r['sps']/1e3:8.0f}{r['payload']/1e6:7.2f}{r['pkts']:10.0f}"
              f"{r['wire']*8/1e6:10.1f}{r['inv']/1e6:20.1f}")
    print(f"all inverse FFTs together: {100*total['inv']/fwd:.1f} % of the forward FFT's arithmetic")


if __name__ == '__main__':
    main(sys.argv)
