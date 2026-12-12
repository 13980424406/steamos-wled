# SPDX-License-Identifier: GPL-2.0+
"""WASAPI loopback capture for the Windows bridge.

The analyser itself is the original, unmodified ``AudioMonitor``: this
module only replaces its capture loop (``_run``) and keeps feeding the
parent's ``feed()`` with the same 48 kHz signed-16-bit mono bytes that
``pw-record`` produces on Linux.
"""

import ctypes
import logging
import os
import struct

from windows.common import bootstrap_paths

bootstrap_paths()

import steamos_wled_bridge as core_bridge  # noqa: E402
import system_state as core_state  # noqa: E402

log = logging.getLogger("steamos_wled_audio")

SAMPLE_RATE = core_state.AUDIO_SAMPLE_RATE
CHUNK_FRAMES = int(SAMPLE_RATE * core_state.AUDIO_CHUNK_SECONDS)

COINIT_MULTITHREADED = 0x0
S_OK = 0x0
S_FALSE = 0x1
RPC_E_CHANGED_MODE = 0x80010106


def initialize_com():
    """Initialize COM (MTA) for the calling capture thread.

    ``soundcard`` initializes COM once, in the thread that imports it
    (``mediafoundation._com`` is a module-level object). A capture thread
    created later, after the monitor was stopped and restarted, inherits
    nothing and every WASAPI call then fails with ``CO_E_NOTINITIALIZED``
    (``0x800401F0``), which is what this call prevents.

    It has to run *after* ``import soundcard``: initializing first makes
    soundcard's own ``CoInitializeEx`` return ``S_FALSE``, which it reports
    as ``Error 0x100000001`` and the import fails.

    Returns True when the caller owns a reference and must call
    :func:`uninitialize_com` when the thread ends.
    """
    if os.name != "nt":
        return False
    try:
        result = ctypes.windll.ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    except (AttributeError, OSError) as exc:  # pragma: no cover - host specific
        log.debug("COM initialization failed: %s", exc)
        return False
    # ctypes returns the HRESULT as a signed int; S_FALSE counts too because
    # COM increments its per-thread reference count in that case as well.
    result &= 0xFFFFFFFF
    if result in (S_OK, S_FALSE):
        return True
    if result == RPC_E_CHANGED_MODE:
        log.debug("COM already initialized in another apartment")
        return False
    log.debug("COM initialization returned 0x%08x", result)
    return False


def uninitialize_com():
    """Release the reference taken by :func:`initialize_com`."""
    if os.name != "nt":
        return
    try:
        ctypes.windll.ole32.CoUninitialize()
    except (AttributeError, OSError) as exc:  # pragma: no cover - host specific
        log.debug("COM uninitialization failed: %s", exc)


def frames_to_pcm16(frames):
    """Downmix float frames in [-1, 1] to little-endian mono s16 bytes.

    ``soundcard`` returns a numpy array shaped ``(frames, channels)``.
    A plain list of floats or of per-channel tuples is accepted too, which
    keeps the conversion testable without a real loopback device.
    """
    if frames is None:
        return b""
    try:
        import numpy as np
    except ImportError:
        return _frames_to_pcm16_python(frames)

    array = np.asarray(frames, dtype=np.float32)
    if array.size == 0:
        return b""
    if array.ndim > 1:
        array = array.mean(axis=1)
    scaled = np.clip(array * 32767.0, -32768.0, 32767.0)
    return scaled.astype("<i2").tobytes()


def _frames_to_pcm16_python(frames):
    out = bytearray()
    for frame in frames:
        if isinstance(frame, (int, float)):
            value = float(frame)
        else:
            channels = list(frame)
            value = sum(float(channel) for channel in channels) / len(channels)
        sample = int(round(max(-1.0, min(1.0, value)) * 32767.0))
        out += struct.pack("<h", sample)
    return bytes(out)


def _loopback_candidates(soundcard):
    try:
        return list(soundcard.all_microphones(include_loopback=True))
    except Exception as exc:
        log.debug("Loopback enumeration failed: %s", exc)
        return []


def _find_loopback(soundcard, device_id):
    """Loopback microphone whose WASAPI id is *device_id*, or None.

    Only ``.id`` is read. ``soundcard.get_microphone()`` indexes every
    endpoint by name first, and a sleeping output answers that property
    read with ``0xE000020B`` - which would disable capture even though the
    wanted device is perfectly usable.
    """
    for candidate in _loopback_candidates(soundcard):
        if getattr(candidate, "isloopback", False) and \
                getattr(candidate, "id", None) == device_id:
            return candidate
    return None


def _find_loopback_by_name(soundcard, device):
    """Best-effort name match for an explicitly configured device."""
    wanted = str(device or "").strip().lower()
    if not wanted:
        return None
    for candidate in _loopback_candidates(soundcard):
        if not getattr(candidate, "isloopback", False):
            continue
        try:
            name = str(candidate.name)
        except Exception:
            continue
        if wanted in name.lower():
            return candidate
    return None


def _resolve_loopback_microphone(soundcard, device=None):
    if device:
        microphone = (_find_loopback(soundcard, device)
                      or _find_loopback_by_name(soundcard, device))
        if microphone is not None:
            return microphone
        return soundcard.get_microphone(device, include_loopback=True)
    speaker = soundcard.default_speaker()
    if speaker is None:
        raise RuntimeError("no default speaker found")
    microphone = _find_loopback(soundcard, speaker.id)
    if microphone is not None:
        return microphone
    # Older soundcard builds hide ``isloopback``: fall back to its own lookup.
    return soundcard.get_microphone(speaker.id, include_loopback=True)


def _device_label(microphone):
    """Device name for the log, or its id when the name cannot be read."""
    try:
        return str(microphone.name)
    except Exception:
        return str(getattr(microphone, "id", "unknown device"))


def _open_recorder(microphone):
    options = dict(samplerate=SAMPLE_RATE, blocksize=CHUNK_FRAMES)
    try:
        return microphone.recorder(channels=2, **options)
    except Exception:
        return microphone.recorder(channels=1, **options)


def _close_recorder(recorder):
    """Stop the stream without letting a WASAPI status code fail the round.

    soundcard only accepts ``S_OK``, so ``IAudioClient::Stop`` returning
    ``S_FALSE`` surfaces as ``Error 0x100000001`` even though the capture
    itself worked.
    """
    try:
        recorder.__exit__(None, None, None)
    except Exception as exc:
        log.debug("Closing the capture stream failed: %s", exc)


class WindowsAudioMonitor(core_state.AudioMonitor):
    """Original analyser, WASAPI loopback as the sample source.

    ``start()`` and ``stop()`` are inherited; they only manage the thread
    that calls ``_run``.  Settings updates, spectrum/beat analysis and the
    level smoothing all remain the parent's.
    """

    def __init__(self, *args, device=None, com_init=None, com_uninit=None,
                 **kwargs):
        self.device = device or os.environ.get("STEAMOS_WLED_AUDIO_DEVICE")
        self._com_init = com_init or initialize_com
        self._com_uninit = com_uninit or uninitialize_com
        super().__init__(*args, **kwargs)
        self._last_error = None

    def _report_unavailable(self, message):
        if message != self._last_error:
            log.info("Audio overlay unavailable (%s); retrying every %gs",
                     message, self.retry_interval)
            self._last_error = message

    def _reset_capture(self):
        self.level = 0.0
        self.peak = 0.0
        self.bass = 0.0
        self._bass_baseline = None
        try:
            self._tonality_window.clear()
        except Exception:
            pass
        self._bass_state = 0.0
        self._bass_state2 = 0.0
        try:
            self._buffer.clear()
        except Exception:
            pass

    def _run(self):
        try:
            import soundcard
        except ImportError:
            log.info("Audio overlay disabled: the 'soundcard' package is "
                     "not installed (pip install soundcard numpy)")
            return
        except Exception as exc:  # pragma: no cover - host specific
            log.info("Audio overlay disabled: %s", exc)
            return

        owns_com = self._com_init()
        try:
            self._capture(soundcard)
        finally:
            if owns_com:
                self._com_uninit()

    def _capture(self, soundcard):
        while not self._stop.is_set():
            try:
                microphone = _resolve_loopback_microphone(
                    soundcard, self.device)
                recorder = _open_recorder(microphone)
                recorder.__enter__()
                try:
                    self._last_error = None
                    log.info("Audio overlay: capturing speaker loopback "
                             "(%s)", _device_label(microphone))
                    while not self._stop.is_set():
                        data = recorder.record(numframes=CHUNK_FRAMES)
                        pcm = frames_to_pcm16(data)
                        if pcm:
                            self.feed(pcm)
                finally:
                    _close_recorder(recorder)
            except Exception as exc:
                self._report_unavailable(exc)
                self._reset_capture()
                if self._stop.wait(self.retry_interval):
                    return
            else:
                self._reset_capture()
                if self._stop.wait(self.retry_interval):
                    return


class WindowsAudioRuntime(core_bridge.AudioRuntime):
    """The original runtime, with a Windows capture monitor."""

    def _start_monitor(self):
        self.monitor = WindowsAudioMonitor(
            self.overlays, **self._options()).start()
