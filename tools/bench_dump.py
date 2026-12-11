"""量 uiautomator dump 的真实成本：这是整条流程里最贵的一步。"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from core.android import ADB, parse_nodes  # noqa: E402

ADB_PATH = r"F:\androidsdk\platform-tools\adb.exe"
SERIAL = "emulator-5556"


def bench(adb: ADB, n: int = 6) -> dict:
    d_shell, d_parse, sizes = [], [], []
    for _ in range(n):
        t0 = time.time()
        adb.shell("uiautomator dump --compressed /sdcard/ui.xml >/dev/null 2>&1")
        t1 = time.time()
        xml = adb.shell("cat /sdcard/ui.xml")
        t2 = time.time()
        nodes = parse_nodes(xml)
        t3 = time.time()
        d_shell.append(t1 - t0)
        d_parse.append(t3 - t2)
        sizes.append((len(xml), sum(1 for _ in nodes)))
    return {
        "dump_ms": 1000 * sum(d_shell) / n,
        "parse_ms": 1000 * sum(d_parse) / n,
        "bytes": sizes[0][0],
        "roots": sizes[0][1],
    }


def main() -> int:
    adb = ADB(serial=SERIAL, adb_path=ADB_PATH)
    print("设备:", adb.devices())
    plain = bench(adb)
    print(f"--compressed dump: {plain['dump_ms']:.0f} ms  (parse {plain['parse_ms']:.1f} ms, "
          f"{plain['bytes']} B)")

    # 对比不带 --compressed
    d = []
    for _ in range(4):
        t0 = time.time()
        adb.shell("uiautomator dump /sdcard/ui.xml >/dev/null 2>&1")
        d.append(time.time() - t0)
    print(f"  无 compressed:  {1000 * sum(d) / len(d):.0f} ms")

    # 一次 adb 往返本身的开销（基线）
    d = []
    for _ in range(4):
        t0 = time.time()
        adb.shell("echo 1")
        d.append(time.time() - t0)
    print(f"  adb 往返基线:   {1000 * sum(d) / len(d):.0f} ms")
    return 0


if __name__ == "__main__":
    sys.exit(main())
