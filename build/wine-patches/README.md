# Madeira's Wine patches

Changes to Wine (the `wine` submodule) that live in this repository until
they are in Wine's own repository. `apply.sh` applies them, in file-name
order, to the `wine` working tree before `build/wine-pe/build-modules.sh`
and `build/wine-i386/build.sh` build Wine modules; it skips a patch that is
already applied, and `apply.sh --revert` takes them out. The `wine`
submodule pin does not change.

| Patch | Purpose | Kill switch | Host test |
|---|---|---|---|
| `0001-winegstreamer-software-video-output.patch` | Defaults `winegstreamer`'s `video_decoder` MFT (`msmpeg2vdec.dll`) to CPU 2D-buffer software output (`MF_SA_D3D_AWARE=0`, `MF_SA_D3D11_AWARE=0`, `MFT_OUTPUT_STREAM_PROVIDES_SAMPLES`) with an enlarged `(16, 32)` sample allocator pool and in-place handling for caller-supplied `samples->pSample`, so DXMT/ElectraPlayer decode H.264 via VideoToolbox without D3D11 NV12 textures or `MF_E_SAMPLEALLOCATOR_EMPTY`. | `MADEIRA_MF_D3D_VIDEO=1` (restores stock D3D11-aware video output) | `tests/host/check-wine-patches.py` |
| `0002-ntdll-futex-zero-waiter-fastpath.patch` | Adds a Dekker-ordered `LONG waiters` counter in the 4-byte trailing padding of 64-bit `struct futex_queue` (preserving the exact 24-byte layout shared with `unix/sync.c` `ios_shared_futex_queues`) so `RtlWakeAddressSingle` and `RtlWakeAddressAll` skip the per-bucket `spin_lock`/`spin_unlock` CAS bounce when `queue->waiters == 0` (~99.6% of wakes in UE5 gameplay). | `MADEIRA_FUTEX_FASTPATH=0` (disables zero-waiter fastpath) | `tests/host/check-ntdll-futex-fastpath.py` |

A patch must apply on the current `wine` pin. When the pin moves, rebase the
patches onto it (or drop a patch the new pin already covers).
