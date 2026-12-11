"""Linux AU10 -> native-rate PCM -> PipeWire. No Windows audio dependencies."""
from __future__ import annotations
import os
import socket
import select
import time
from client.linux.audio_gate import INJECTION
from client.common.stream_guard import StreamGuard
from client.common.audio import (
    MAGIC, INJECT_RATE, STATS, MONITOR, PROBE_PATH, ProbeWriter, Agc,
    decode_au10, pcm_levels, resample_s16, upmix_stereo,
)

LINUX_SINK = "portclaim_mic"

class PulsePaplay:
    """Play s16le mono into a Pulse/PipeWire sink (PortClaim Mic)."""

    def __init__(self, sink: str, rate: int = INJECT_RATE) -> None:
        import subprocess

        self.proc = subprocess.Popen(
            [
                "paplay",
                "--raw",
                f"--rate={rate}",
                "--channels=1",
                "--format=s16le",
                f"--device={sink}",
            ],
            stdin=subprocess.PIPE, bufsize=0,
        )
        self.sink = sink
        self.rate = rate
        try:
            os.set_blocking(self.proc.stdin.fileno(), False)
        except BaseException:
            self.close()
            raise

    def write(self, pcm: bytes) -> None:
        # A full native pipe must not trap a stream-cut behind an indefinite write.
        fd = self.proc.stdin.fileno()
        pending = memoryview(pcm)
        deadline = time.monotonic() + .5
        while pending and not INJECTION.blocked.is_set():
            if self.proc.poll() is not None:
                raise OSError(f"paplay exited {self.proc.returncode}")
            if time.monotonic() >= deadline:
                raise OSError('Microphone injection stalled')
            if not select.select([], [fd], [], .025)[1]:
                continue
            try:
                pending = pending[os.write(fd, pending):]
            except BlockingIOError:
                continue

    def close(self) -> None:
        import subprocess
        try:
            # Terminate rather than drain queued PCM after an explicit stream cut.
            if self.proc.poll() is None:
                self.proc.terminate()
            self.proc.wait(timeout=.5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=.5)
        finally:
            if self.proc.stdin:
                self.proc.stdin.close()
        if self.proc.poll() is None:
            raise OSError('Microphone player shutdown unconfirmed')


def _pulse_sinks() -> list[str]:
    import subprocess

    try:
        out = subprocess.check_output(["pactl", "list", "short", "sinks"], text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return []
    names = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            names.append(parts[1])
    return names


def pick_linux_sink(explicit: str) -> str:
    names = _pulse_sinks()
    want = (explicit or os.environ.get("USB_LOOM_MIC_DEVICE") or LINUX_SINK).strip()
    if want in names:
        return want
    needle = want.lower()
    for name in names:
        if needle and needle in name.lower():
            return name
    if LINUX_SINK in names:
        return LINUX_SINK
    raise OSError(
        "no PipeWire sink portclaim_mic — start portclaim.service (owned mic helper) "
        f"(have: {names or 'none'})"
    )


def serve(port: int, device_name: str, monitor: bool = False) -> None:
    STATS.update(error="", listening=False)
    player = None
    attached = False
    probe = ProbeWriter(PROBE_PATH)
    try:
        sink = pick_linux_sink(device_name)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(("0.0.0.0", port))
            sock.settimeout(0.05)
            INJECTION.attach()
            attached = True
            STATS.update(au10_device=sink, listening=True, monitor=False)
            MONITOR["enabled"] = False
            print(f"AU10 listening UDP {port} (native-rate PCM → PipeWire {sink})", flush=True)
            if monitor:
                print("Linux speaker monitoring is not implemented; leaving it off", flush=True)
            agc = Agc()
            guard = StreamGuard(timeout=0.5)
            packets = 0
            last_packet = time.monotonic()
            while True:
                if player is not None and (INJECTION.blocked.is_set() or time.monotonic() - last_packet > .3):
                    closing, player = player, None
                    try:
                        closing.close()
                    except Exception:
                        INJECTION.closed(False)
                        raise
                    INJECTION.closed()
                    STATS.update(au10_last=0.0, au10_rms=0.0, au10_peak=0.0)
                try:
                    data, _addr = sock.recvfrom(65535)
                except socket.timeout:
                    continue
                if INJECTION.blocked.is_set():
                    continue  # Drain/drop even in-flight UDP; never retain for unmute.
                decoded = decode_au10(data)
                if decoded is None:
                    continue
                seq, rate, channels, pcm = decoded
                if channels != 1:
                    STATS["error"] = "AU10 Linux expects mono PCM"
                    continue
                if not guard.accept(seq, time.monotonic()):
                    continue
                if player is None or player.rate != rate:
                    if player is not None:
                        closing, player = player, None
                        closing.close()
                    # PipeWire's stateful resampler owns conversion, not a fresh
                    # Python interpolation loop on every ten-millisecond packet.
                    INJECTION.opened()  # Reserve before native spawn; cut cannot falsely acknowledge idle.
                    player = PulsePaplay(sink, rate)
                if INJECTION.blocked.is_set():
                    continue
                probe.push(pcm, rate)
                levels = pcm_levels(pcm)
                player.write(agc.apply(pcm, levels))
                if INJECTION.blocked.is_set():
                    continue
                INJECTION.forwarded()
                last_packet = time.monotonic()
                packets += 1
                STATS.update(error="", au10_last=time.time(), au10_packets=packets,
                             au10_rms=levels[0], au10_peak=levels[1], au10_rate=rate)
                if packets == 1 or packets % 500 == 0:
                    print(f"AU10 frames {packets}; native rate {rate}Hz; rms={levels[0]:.0f}", flush=True)
    except KeyboardInterrupt:
        print("AU10 sink stopped", flush=True)
    except (OSError, ValueError) as exc:
        if attached and player is None and not INJECTION.snapshot()['quiescent']:
            INJECTION.closed(False)
        STATS["error"] = str(exc)
        print(f"AU10 linux inject failed: {exc}", flush=True)
    finally:
        STATS["listening"] = False
        try:
            if player is not None:
                try:
                    player.close()
                except Exception:
                    INJECTION.closed(False)
                    raise
                INJECTION.closed()
        finally:
            if attached:
                INJECTION.detach()
                probe.flush()  # Probe I/O must never skip cleanup or overwrite a probe on refused attach.
