# Pre-planned FFTW wisdom cache, keyed by CPU model

Planning the RX888 MkII forward FFT (`rof3240000`, 129.6 MHz / 20 ms
block / overlap 5) from scratch takes **hours** on a fresh host, which
makes greenfield installs painful.  DASI builds share a small set of CPU
models, so this directory caches wisdom pre-planned on a reference
machine.

It lives in sigmond (not the ka9q-radio fork) deliberately: the fork's
`main` feeds pull requests to upstream ka9q-radio (e.g. ka9q#222), and
host-tuning data must never ride along in one.  sigmond is our own repo
and is present on every install.

Layout — one pair per CPU model:

    wisdomf-<slug>       FFTW single-precision system wisdom
                         (the /etc/fftw/wisdomf produced by fftwf-wisdom
                         over sigmond's full profile list)
    wisdomf-<slug>.cpu   the exact /proc/cpuinfo "model name" line of
                         the machine that planned it

smd's `_seed_bundled_wisdom` (called at the top of the wisdom step)
compares the host's model name against each `.cpu` sidecar; on an exact
match it seeds `/etc/fftw/wisdomf` from the paired file (only when no
wisdom exists yet), then runs `fftwf-wisdom` as usual — which verifies
and skips the already-planned transforms in seconds.  On a mismatch
nothing happens and the full planning pass runs exactly as before.

To add a new CPU model: on a machine of that model whose wisdom is fully
planned, copy `/etc/fftw/wisdomf` here as `wisdomf-<slug>` and write its
`model name` line to `wisdomf-<slug>.cpu`.

Entries:
- `wisdomf-amd-ryzen-7-5825u` — AMD Ryzen 7 5825U (B4, 2026-07-23)
- `wisdomf-amd-ryzen-7-6800u` — AMD Ryzen 7 6800U (G3ZIL, bare metal, 2026-11-19)
- `wisdomf-amd-ryzen-7-8745hs-w-radeon-780m-graphics` — AMD Ryzen 7 8745HS (W0WWV, bare metal, 2026-11-23; FFTW 3.3.11 avx512 format, so only hosts whose radiod links a 3.3.11 avx512 libfftw3f can use it)
- `wisdomf-intel-core-i5-6500t-2-50ghz` — Intel Core i5-6500T (AI6VN-2, 3-vCPU Proxmox VM, 2026-11-25; FFTW 3.3.10 Debian 13, full fresh plan incl. rof3240000, ~3 h)
- `wisdomf-amd-ryzen-5-5500u` — AMD Ryzen 5 5500U (N6GN4, bare metal, 2026-12-07; FFTW 3.3.10 Ubuntu 24.04, full fresh plan incl. rof3240000 on radiod's isolated core at 3.2 GHz with radiod and clients stopped, 162 profiles, ~3 h 14 m)
