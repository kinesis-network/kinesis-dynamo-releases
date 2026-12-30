"""What a supplier's machine can really do, measured from inside a container on it, in about a minute.

Kinesis starts this file in a plain python image on the machine, so it needs nothing but the standard library. The GPU
part talks to the driver itself (libcuda, which the NVIDIA runtime puts in the container) and brings its kernels as PTX
text, which the driver compiles for the card.

It is no part of dynamo and comes with no release of it. It lies here because it runs where dynamo runs, and a merge to
main publishes it beside the install script (.github/workflows/machine-check.yml), where Kinesis fetches it.

Prints one line of JSON per part, as soon as it is known, and {"part": "done"} at the end. Other programs read these
lines: a field may be added, never renamed. A part that a person is told about has a verdict: good, slow, busy
(another program holds the card), faulty (it gives wrong answers) or unknown. The verdict is given here and nowhere else.
Each part runs in a process of its own with a time limit: a driver or a disk that hangs costs that part's result, not the
check.

usage: machine_check.py [--no-card] [--no-line]
"""

import contextlib
import ctypes
import json
import mmap
import os
import signal
import socket
import ssl
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

MIB = 1 << 20

# fma: long chains of 32-bit multiply-adds in registers, the way a model or a render keeps a card busy.
# mix: a chain of integer steps whose end is known without a GPU, so a card that computes wrongly is seen.
PTX = b"""
.version 6.0
.target sm_30
.address_size 64
.visible .entry fma(.param .u64 out, .param .u32 rounds) {
  .reg .f32 %x<9>;
  .reg .f32 %a, %b;
  .reg .u32 %n, %i, %g, %t;
  .reg .u64 %p, %o;
  .reg .pred %q;
  ld.param.u64 %p, [out];
  cvta.to.global.u64 %p, %p;
  ld.param.u32 %n, [rounds];
  mov.u32 %t, %tid.x;
  mov.u32 %g, %ctaid.x;
  mov.u32 %i, %ntid.x;
  mad.lo.u32 %t, %g, %i, %t;
  cvt.rn.f32.u32 %x0, %t;
  mov.f32 %a, 0f3F7FFFEF;
  mov.f32 %b, 0f3A83126F;
  add.f32 %x1, %x0, 0f3F800000;
  add.f32 %x2, %x0, 0f40000000;
  add.f32 %x3, %x0, 0f40400000;
  add.f32 %x4, %x0, 0f40800000;
  add.f32 %x5, %x0, 0f40A00000;
  add.f32 %x6, %x0, 0f40C00000;
  add.f32 %x7, %x0, 0f40E00000;
loop:
FMAS
  sub.u32 %n, %n, 1;
  setp.ne.u32 %q, %n, 0;
  @%q bra loop;
  add.f32 %x0, %x0, %x1;
  add.f32 %x2, %x2, %x3;
  add.f32 %x4, %x4, %x5;
  add.f32 %x6, %x6, %x7;
  add.f32 %x0, %x0, %x2;
  add.f32 %x4, %x4, %x6;
  add.f32 %x0, %x0, %x4;
  mul.wide.u32 %o, %t, 4;
  add.u64 %p, %p, %o;
  st.global.f32 [%p], %x0;
  ret;
}
.visible .entry mix(.param .u64 out, .param .u32 rounds, .param .u32 seed) {
  .reg .u32 %n, %s, %i, %g, %t, %v;
  .reg .u64 %p, %o;
  .reg .pred %q;
  ld.param.u64 %p, [out];
  cvta.to.global.u64 %p, %p;
  ld.param.u32 %n, [rounds];
  ld.param.u32 %s, [seed];
  mov.u32 %t, %tid.x;
  mov.u32 %g, %ctaid.x;
  mov.u32 %i, %ntid.x;
  mad.lo.u32 %t, %g, %i, %t;
  add.u32 %v, %s, %t;
again:
  mad.lo.u32 %v, %v, 1664525, 1013904223;
  sub.u32 %n, %n, 1;
  setp.ne.u32 %q, %n, 0;
  @%q bra again;
  mul.wide.u32 %o, %t, 4;
  add.u64 %p, %p, %o;
  st.global.u32 [%p], %v;
  ret;
}
"""
FMAS_PER_LOOP = 64
PTX = PTX.replace(
    b"FMAS",
    b"\n".join(b"  fma.rn.f32 %%x%d, %%x%d, %%a, %%b;" % (i % 8, i % 8) for i in range(FMAS_PER_LOOP)),
)
GROUP, GROUPS = 256, 4096
THREADS = GROUP * GROUPS


START = time.perf_counter()

# Below this share of what the card is built for it is slow, or busy when another program uses it.
SLOW_CARD_PERCENT = 70
# A card that is used this much by something else, a minute after it should be free, is somebody's.
BUSY_PERCENT = 10
# And one with this much of its memory in use, however idle: a customer's model finds no room beside it.
TAKEN_PERCENT = 50
# A hard disk reads about 150 MB/s, any solid-state one more than 400.
SLOW_DISK_MBPS = 200
# 50 Mbit/s: a 10 GB app takes half an hour to arrive.
SLOW_LINE_MBPS = 6


class Driver:
    """The few calls this needs of one of the driver's libraries. An error raises with the call's name, and each call is
    named before it is made: the last one is where a part that hangs was."""

    def __init__(self, library):
        self.lib = ctypes.CDLL(library)

    def __call__(self, name, *args):
        print(f"{name} at {time.perf_counter() - START:.2f} s", file=sys.stderr, flush=True)
        code = getattr(self.lib, name)(*args)
        if code:
            raise RuntimeError(f"{name} answered {code}")


def idle(patience=60.0, calm=3.0):
    """Waits until no card is busy: the idle job that ran here may still be stopping. A card that stays busy does somebody
    else's work, and a customer would share it. A driver that refuses a question about one card leaves the others' answers."""
    nvml = Driver("libnvidia-ml.so.1")
    nvml("nvmlInit_v2")
    count, devices = ctypes.c_uint(), []
    nvml("nvmlDeviceGetCount_v2", ctypes.byref(count))
    for index in range(count.value):
        devices.append(ctypes.c_void_p())
        with contextlib.suppress(RuntimeError):
            nvml("nvmlDeviceGetHandleByIndex_v2", index, ctypes.byref(devices[-1]))

    def busy(device):
        rates = (ctypes.c_uint * 2)()
        with contextlib.suppress(RuntimeError):
            nvml("nvmlDeviceGetUtilizationRates", device, rates)
        return rates[0]

    first, begun = [busy(device) for device in devices], time.perf_counter()
    free_since, now = None, first
    while (waited := time.perf_counter() - begun) < patience:
        if max(now, default=0) >= BUSY_PERCENT:
            free_since = None
        elif free_since is None:
            free_since = waited
        elif waited - free_since >= calm:
            break
        time.sleep(0.5)
        now = [busy(device) for device in devices]
    taken = []
    for device in devices:
        memory = (ctypes.c_uint64 * 3)()
        with contextlib.suppress(RuntimeError):
            nvml("nvmlDeviceGetMemoryInfo", device, memory)
        total, free, used = memory
        taken.append(round(100 * used / (total or 1)))
    return {
        "busyPercent": now,
        "busyPercentAtFirst": first,
        "waited": round(free_since or waited),
        "memoryUsedPercent": taken,
    }


def built_for(cuda, device):
    """The multiply-adds a card can do by its own word, in TFLOPS: units, times two, times the clock it is sold with."""

    def attribute(number):
        value = ctypes.c_int()
        cuda("cuDeviceGetAttribute", ctypes.byref(value), number, device)
        return value.value

    kilohertz, processors, major, minor = (attribute(number) for number in (13, 16, 75, 76))
    # 32-bit units per multiprocessor: 64 in Volta, Turing, the P100 and the A100's kind, 128 in every other one since
    # Maxwell.
    units = 64 if major == 7 or (major, minor) in ((6, 0), (8, 0)) else 128
    return processors * units * 2 * kilohertz * 1e3 / 1e12


def gpu(seconds=4.0):
    cuda = Driver("libcuda.so.1")
    cuda("cuInit", 0)
    u64, u32, size = ctypes.c_uint64, ctypes.c_uint32, ctypes.c_size_t
    count, driver = ctypes.c_int(), ctypes.c_int()
    cuda("cuDriverGetVersion", ctypes.byref(driver))
    cuda("cuDeviceGetCount", ctypes.byref(count))
    cards = []
    for index in range(count.value):
        device, context, module = ctypes.c_int(), ctypes.c_void_p(), ctypes.c_void_p()
        name, uuid, total, free = ctypes.create_string_buffer(100), (ctypes.c_ubyte * 16)(), size(), size()
        cuda("cuDeviceGet", ctypes.byref(device), index)
        cuda("cuDeviceGetName", name, 100, device)
        cuda("cuDeviceGetUuid", uuid, device)
        cuda("cuCtxCreate_v2", ctypes.byref(context), 0, device)
        try:
            cuda("cuMemGetInfo_v2", ctypes.byref(free), ctypes.byref(total))
            # Options 5 and 6: where the driver's compiler writes its errors, and how much fits.
            log = ctypes.create_string_buffer(1000)
            keys, values = (ctypes.c_int * 2)(5, 6), (ctypes.c_void_p * 2)(ctypes.addressof(log), 1000)
            try:
                cuda("cuModuleLoadDataEx", ctypes.byref(module), ctypes.c_char_p(PTX), 2, keys, values)
            except RuntimeError as error:
                raise RuntimeError(f"{error}: {log.value.decode(errors='replace').strip()}") from None
            fma, mix = ctypes.c_void_p(), ctypes.c_void_p()
            cuda("cuModuleGetFunction", ctypes.byref(fma), module, b"fma")
            cuda("cuModuleGetFunction", ctypes.byref(mix), module, b"mix")
            out = u64()
            cuda("cuMemAlloc_v2", ctypes.byref(out), size(THREADS * 4))

            def launch(kernel, *values):
                pointers = (ctypes.c_void_p * len(values))(
                    *[ctypes.cast(ctypes.pointer(value), ctypes.c_void_p) for value in values]
                )
                begun = time.perf_counter()
                cuda("cuLaunchKernel", kernel, GROUPS, 1, 1, GROUP, 1, 1, 0, None, pointers, None)
                cuda("cuCtxSynchronize")
                return time.perf_counter() - begun

            # Right answers: x -> x * A + C, n times, is x * A^n + C * (A^n - 1) / (A - 1) in 32 bits.
            seed, rounds = int.from_bytes(os.urandom(4), "little"), 20_000
            launch(mix, out, u32(rounds), u32(seed))
            answers = (u32 * THREADS)()
            cuda("cuMemcpyDtoH_v2", answers, out, size(THREADS * 4))
            a, c, scale, shift = 1664525, 1013904223, 1, 0
            for bit in bin(rounds)[2:]:
                scale, shift = scale * scale, shift * scale + shift
                if bit == "1":
                    scale, shift = scale * a, shift * a + c
                scale, shift = scale & 0xFFFFFFFF, shift & 0xFFFFFFFF
            wrong = sum(answers[i] != ((seed + i) * scale + shift) & 0xFFFFFFFF for i in range(THREADS))
            if wrong:
                # Said at once: such a card may well not survive the rest.
                return {"cuda": driver.value, "cards": [*cards, {"name": name.value.decode(), "wrongAnswers": wrong}]}

            # Speed: grow the work until one launch is a fraction of a second, then keep the card busy.
            work = 200
            while (took := launch(fma, out, u32(work))) < 0.15 and work < 1 << 28:
                work = int(work * min(8, 0.25 / max(took, 1e-4)))
            speeds, end = [], time.perf_counter() + seconds
            while time.perf_counter() < end:
                speeds.append(THREADS * work * FMAS_PER_LOOP * 2 / launch(fma, out, u32(work)))

            def bytes_per_second(times, moved, *call):
                """The middle of some copies, of fewer on a card that another program keeps waiting."""
                copies, until = [], time.perf_counter() + 3
                while len(copies) < times and (not copies or time.perf_counter() < until):
                    begun = time.perf_counter()
                    cuda(*call)
                    cuda("cuCtxSynchronize")
                    copies.append(moved / (time.perf_counter() - begun))
                return statistics.median(copies)

            # Memory: a copy inside the card reads and writes each byte once. The slot: from the computer's to the card's.
            block, here, there, host = size(min(256 * MIB, free.value // 4)), u64(), u64(), ctypes.c_void_p()
            cuda("cuMemAlloc_v2", ctypes.byref(here), block)
            cuda("cuMemAlloc_v2", ctypes.byref(there), block)
            memory, slot = bytes_per_second(24, 2 * block.value, "cuMemcpyDtoD_v2", there, here, block), None
            with contextlib.suppress(RuntimeError):
                cuda("cuMemAllocHost_v2", ctypes.byref(host), block)
                slot = round(bytes_per_second(5, block.value, "cuMemcpyHtoD_v2", here, host, block) / 1e9, 1)
                cuda("cuMemFreeHost", host)
            speed, full = statistics.median(speeds) / 1e12, built_for(cuda, device)
            cards.append(
                {
                    "name": name.value.decode(),
                    "uuid": "GPU-%s-%s-%s-%s-%s"
                    % tuple(bytes(uuid).hex()[i:j] for i, j in ((0, 8), (8, 12), (12, 16), (16, 20), (20, 32))),
                    "memoryBytes": total.value,
                    "freeBytes": free.value,
                    "wrongAnswers": wrong,
                    "teraflops": round(speed, 3),
                    "fullTeraflops": round(full, 3),
                    "percent": round(min(100, 100 * speed / full), 1),
                    "slowestTeraflops": round(min(speeds) / 1e12, 3),
                    "memoryGBps": round(memory / 1e9, 1),
                    "slotGBps": slot,
                }
            )
        finally:
            with contextlib.suppress(RuntimeError):
                cuda("cuCtxDestroy_v2", context)
    return {"cuda": driver.value, "cards": cards}


def processor():
    import hashlib

    fields = dict(line.split(":")[:2] for line in open("/proc/meminfo"))
    block, done, end = bytes(MIB), 0, time.perf_counter() + 1.0
    begun = time.perf_counter()
    while time.perf_counter() < end:
        hashlib.sha256(block).digest()
        done += 1
    model = next((line.split(":", 1)[1].strip() for line in open("/proc/cpuinfo") if line.startswith("model name")), "")
    return {
        "model": model,
        "threads": os.cpu_count(),
        "sha256MBps": round(done * MIB / (time.perf_counter() - begun) / 1e6),
        "ramBytes": int(fields["MemTotal"].split()[0]) * 1024,
        "ramFreeBytes": int(fields["MemAvailable"].split()[0]) * 1024,
    }


def disk(size=256 * MIB, seconds=8.0):
    """Writes a file the disk can't shrink or keep in memory, and reads it past the cache; less of it on a slow disk. No
    more than that: on Windows the Linux disk is a file that grows, and does not shrink again."""
    folder = tempfile.mkdtemp(prefix="check-")
    path, room = os.path.join(folder, "block"), os.statvfs(folder)
    free = room.f_bavail * room.f_frsize
    step = 64 * MIB
    pattern = os.urandom(4 * MIB)
    block = mmap.mmap(-1, len(pattern))
    block.write(pattern)

    def whole(count):
        """Part of a block says nothing about the disk's answers."""
        if count < len(block):
            raise OSError(f"{count} bytes of a block")
        return count

    try:
        if free < 4 * size:
            raise OSError(f"{free // MIB} MiB free")
        fd, wrote, begun = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600), 0, time.perf_counter()
        while wrote < size and time.perf_counter() - begun < seconds:
            block[0:8] = wrote.to_bytes(8, "little")
            wrote += whole(os.write(fd, block))
            # Step by step: a disk that is slow to take what the memory holds for it is seen before that is a gigabyte.
            if wrote % step == 0:
                os.fdatasync(fd)
        os.fdatasync(fd)
        write_speed = wrote / (time.perf_counter() - begun)
        os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        os.close(fd)
        try:
            fd, past_cache = os.open(path, os.O_RDONLY | os.O_DIRECT), True
        except OSError:
            fd, past_cache = os.open(path, os.O_RDONLY), False
        got, spent, wrong = 0, 0.0, 0
        while spent < seconds:
            begun = time.perf_counter()
            count = os.readv(fd, [block])
            spent += time.perf_counter() - begun
            if not count:
                break
            wrong += block[: whole(count)] != got.to_bytes(8, "little") + pattern[8:]
            got += count
        read_speed = got / spent
        os.close(fd)
    finally:
        if os.path.exists(path):
            os.unlink(path)
        os.rmdir(folder)
    return {
        "freeBytes": free,
        "writeMBps": round(write_speed / 1e6),
        "readMBps": round(read_speed / 1e6),
        "readPastCache": past_cache,
        "wroteMB": round(wrote / 1e6),
        "wrongBlocks": wrong,
    }


# Where the line is measured from: a model file, as customers' apps fetch, then Cloudflare's own test, which refuses an
# address that asks often. The second only where the first gave nothing or little: that can be its server, not the line.
MODEL = ("https://huggingface.co/openai-community/gpt2/resolve/main/model.safetensors", 548_105_171)


def line(streams=6):
    """The internet line over several connections, without the slow start. Each part fails by itself."""
    host = "speed.cloudflare.com"
    result, failed, delays = {}, [], []
    try:
        for _ in range(5):
            begun = time.perf_counter()
            socket.create_connection((host, 443), 5).close()
            delays.append((time.perf_counter() - begun) * 1000)
        result["delayMs"] = round(statistics.median(delays), 1)
    except OSError as error:
        failed.append(f"delay: {type(error).__name__}: {error}")

    def measure(seconds, enough, stream):
        """Bytes per second after the first moments, for `seconds` or until `enough` came: a fast line is known sooner."""
        moved, stop, errors = [0] * streams, [time.perf_counter() + seconds], []

        def run(i):
            try:
                while time.perf_counter() < stop[0]:
                    stream(i, moved, stop)
            except Exception as error:  # noqa: BLE001: one broken stream leaves the others
                errors.append(f"{type(error).__name__}: {error}")

        threads = [threading.Thread(target=run, args=(i,), daemon=True) for i in range(streams)]
        for thread in threads:
            thread.start()
        time.sleep(min(1.5, seconds / 3))
        begun, before = time.perf_counter(), sum(moved)
        time.sleep(1)
        while time.perf_counter() < stop[0] - 0.5 and sum(moved) < enough:
            time.sleep(0.1)
        speed = (sum(moved) - before) / (time.perf_counter() - begun)
        stop[0] = 0
        for thread in threads:
            thread.join(1)
        if speed == 0:
            raise RuntimeError("; ".join(errors[:2]) or "nothing came")
        return round(speed / 1e6, 2)

    headers = {"User-Agent": "Mozilla/5.0 (compatible; machine-check)"}

    def fetch(url, more, i, moved, stop):
        with urllib.request.urlopen(urllib.request.Request(url, headers={**headers, **more}), timeout=10) as answer:
            while time.perf_counter() < stop[0] and (part := answer.read(256 * 1024)):
                moved[i] += len(part)

    def model(i, moved, stop):
        url, size = MODEL
        begin = int.from_bytes(os.urandom(4), "big") % (size - 64 * MIB)
        fetch(url, {"Range": f"bytes={begin}-{begin + 64 * MIB - 1}"}, i, moved, stop)

    def cloudflare(i, moved, stop):
        fetch(f"https://{host}/__down?bytes=50000000", {}, i, moved, stop)

    data = os.urandom(256 * 1024)

    def upload(i, moved, stop):
        total = 25_000_000
        plain = socket.create_connection((host, 443), 10)
        with ssl.create_default_context().wrap_socket(plain, server_hostname=host) as connection:
            head = f"POST /__up HTTP/1.1\r\nHost: {host}\r\nContent-Length: {total}\r\nConnection: close\r\n"
            head += "".join(f"{name}: {value}\r\n" for name, value in headers.items())
            connection.sendall(head.encode() + b"\r\n")
            sent = 0
            while sent < total and time.perf_counter() < stop[0]:
                part = data[: min(len(data), total - sent)]
                connection.sendall(part)
                sent += len(part)
                moved[i] += len(part)

    for name, stream in (("huggingface.co", model), (host, cloudflare)):
        try:
            speed = measure(8, 200 * MIB, stream)
            if speed > result.get("downMBps", 0):
                result.update(downMBps=speed, downFrom=name)
            if speed >= SLOW_LINE_MBPS:
                break
        except RuntimeError as error:
            failed.append(f"{name}: {error}")
    try:
        result["upMBps"] = measure(5, 50 * MIB, upload)
    except RuntimeError as error:
        failed.append(f"upload: {error}")
    return {**result, **({"failed": failed} if failed else {})}


PARTS = {"idle": (idle, 90), "gpu": (gpu, 60), "processor": (processor, 15), "disk": (disk, 60), "line": (line, 60)}
# The cards of a machine are tested one after the other, each in about ten seconds.
SECONDS_PER_MORE_CARD = 20


def bounded(name, limit):
    """One part in a process of its own, ended when its time is up. A process the system can't end is left behind."""
    command = [sys.executable, os.path.abspath(__file__), "--part", name]
    # In memory: a disk that is full or stuck costs its own part only.
    with open(os.memfd_create("steps"), "w+") as steps:
        child = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=steps, text=True)
        try:
            said = child.communicate(timeout=limit)[0]
        except subprocess.TimeoutExpired:
            child.kill()
            steps.seek(0)
            return {"error": f"not done after {limit} s", "lastStep": (steps.read().splitlines() or [""])[-1]}
    return json.loads(said) if said else {"error": f"stopped with code {child.returncode}"}


def card_verdict(result, before):
    """`before`: what the idle part found."""
    cards = result.get("cards")
    if any(card["wrongAnswers"] for card in cards or []):
        return "faulty"
    if max(before.get("memoryUsedPercent") or [0]) > TAKEN_PERCENT:
        return "busy"
    if cards and min(card["percent"] for card in cards) >= SLOW_CARD_PERCENT:
        return "good"
    if max(before.get("busyPercent") or [0]) >= BUSY_PERCENT:
        return "busy"
    return "slow" if cards else "unknown"


def disk_verdict(result, before):
    if "readMBps" not in result:
        return "unknown"
    return "faulty" if result["wrongBlocks"] else "slow" if result["readMBps"] < SLOW_DISK_MBPS else "good"


def line_verdict(result, before):
    if "downMBps" not in result:
        return "unknown"
    return "slow" if result["downMBps"] < SLOW_LINE_MBPS else "good"


VERDICTS = {"gpu": card_verdict, "disk": disk_verdict, "line": line_verdict}


def main(args):
    if "--part" in args:
        try:
            result = PARTS[args[args.index("--part") + 1]][0]()
        except Exception as error:  # noqa: BLE001: a part that fails is a result
            result = {"error": f"{type(error).__name__}: {error}"[:300]}
        print(json.dumps(result))
        return
    # The first process of a container ignores a stop it does not handle, and the machine's owner may be waiting.
    signal.signal(signal.SIGTERM, lambda *_: os._exit(143))
    left_out = {"idle", "gpu"} if "--no-card" in args else set()
    if "--no-line" in args:
        left_out.add("line")
    before = {}
    for name, (_, limit) in PARTS.items():
        if name in left_out:
            continue
        if name == "gpu":
            # Of a driver that did not say how many cards there are, eight. In all under the ten minutes node-manager waits.
            count = len(before.get("busyPercent") or [0] * 8)
            limit = min(300, limit + SECONDS_PER_MORE_CARD * (count - 1))
        begun = time.perf_counter()
        result = bounded(name, limit)
        if name == "idle":
            before = result
        if name in VERDICTS:
            result = {"verdict": VERDICTS[name](result, before), **result}
        print(json.dumps({"part": name, **result, "seconds": round(time.perf_counter() - begun, 1)}), flush=True)
    print(json.dumps({"part": "done"}), flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
