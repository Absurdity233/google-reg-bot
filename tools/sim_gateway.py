"""
GSM 模块 / 短信猫 发送工具（AT 指令）
=====================================

用途：当你拿到**真实 SIM**（实体卡或语音+短信 eSIM 装在一台设备里）时，
需要让"某个号码"真的发一条短信出去。这个工具用 AT 指令驱动 GSM 模块
（USB 短信猫 / 8 口、16 口 SIM bank / 开发板上的模组都行）。

为什么需要它：Google 的验证门要的是**设备主动发出一条短信**，而短信的
目标号码和正文是设备端自己拼的（网页端根本不知道）。所以流程是：

    1) 在带 SIM 的安卓设备上走一遍验证页 → 抓出 `sms:<号码>?body=<code>`
       （tools/sms_intent_capture.py）
    2) 拿到"发到哪、发什么"之后，就可以用本工具在**没有屏幕**的模块上
       批量补发（一个人守着 N 个 SIM bank 端口）

用法
----
    python tools/sim_gateway.py --list
    python tools/sim_gateway.py --port COM3 --to +15551234567 --body "G-123456" --dry-run
    python tools/sim_gateway.py --port COM3 --to +15551234567 --body "G-123456"

AT 流程（文本模式）
------------------
    AT                      → OK
    AT+CMGF=1               → OK          设为文本模式
    AT+CSCS="GSM"           → OK          字符集（非 ASCII 自动切 UCS2）
    AT+CMGS="+1555..."      → >           等待输入提示符
    <body>\x1a              → +CMGS: 12 OK 成功；+CMS ERROR 失败

注意
----
* 模块必须能发**国际短信**（有些物联网卡默认关国际短信）。
* 目标号码可能是短号；短号能否被模块直发取决于运营商。
* 本工具只负责"发出去"，不负责绕过 Google 的判定。
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


# --------------------------------------------------------------------------
# 纯函数（可单测，不需要硬件）
# --------------------------------------------------------------------------
def normalize_number(number: str) -> str:
    """只保留 + 和数字；去掉空格、括号、短横线"""
    n = "".join(ch for ch in (number or "") if ch.isdigit() or ch == "+")
    if n.count("+") > 1 or ("+" in n and not n.startswith("+")):
        n = "+" + n.replace("+", "")
    return n


def needs_ucs2(body: str) -> bool:
    """非 ASCII 一律走 UCS2，否则模块会截断/乱码"""
    try:
        body.encode("ascii")
        return False
    except UnicodeEncodeError:
        return True


def build_at_sequence(number: str, body: str) -> list[str]:
    """
    返回要依次写入模块的指令。最后一条是正文 + Ctrl-Z（\\x1a）。
    调用方负责在每条之后等 OK / > 提示符。
    """
    num = normalize_number(number)
    if not num:
        raise ValueError("号码为空")
    cmgs = f'AT+CMGS="{num}"'
    charset = 'AT+CSCS="UCS2"' if needs_ucs2(body) else 'AT+CSCS="GSM"'
    return [
        "AT",
        charset,
        "AT+CMGF=1",
        cmgs,
        body + "\x1a",
    ]


def parse_result(text: str) -> tuple[bool, str]:
    """
    解析模块的最终回显。
    成功特征：+CMGS: <n> 且最后一个状态是 OK
    失败特征：ERROR / +CMS ERROR: <code>
    """
    low = (text or "").upper()
    if "+CMS ERROR" in low:
        code = low.split("+CMS ERROR")[-1].strip(" :\r\n")[:40]
        return False, f"+CMS ERROR {code}"
    if "ERROR" in low and "+CMGS" not in low:
        return False, "ERROR（模块拒绝：检查号码格式/国际短信权限）"
    if "+CMGS" in low:
        idx = low.split("+CMGS")[-1].strip(" :\r\n").split()[0]
        return True, f"已发送，模块序号 {idx}"
    return False, "没有收到 +CMGS 回执"


# --------------------------------------------------------------------------
# 硬件
# --------------------------------------------------------------------------
def list_ports() -> int:
    try:
        from serial.tools import list_ports as lp
    except ImportError:
        print("需要 pyserial：python -m pip install pyserial")
        return 2
    ports = list(lp.comports())
    if not ports:
        print("没有发现串口。插上 GSM 模块后重试。")
        return 1
    for p in ports:
        print(f"  {p.device:12s} {p.description}")
    return 0


def send(port: str, number: str, body: str, baud: int = 115200,
         timeout: float = 30.0, dry_run: bool = False) -> int:
    seq = build_at_sequence(number, body)
    if dry_run:
        print(f"[dry-run] {port} @ {baud}  号码={normalize_number(number)}")
        for i, cmd in enumerate(seq):
            shown = cmd.replace("\x1a", "<Ctrl-Z>")
            print(f"  {i + 1}. {shown}")
        print("\n[dry-run] 未打开串口。")
        return 0

    try:
        import serial
    except ImportError:
        print("需要 pyserial：python -m pip install pyserial")
        return 2

    print(f"打开 {port} @ {baud} …")
    try:
        ser = serial.Serial(port, baud, timeout=2)
    except Exception as exc:  # noqa: BLE001
        print(f"[X] 打不开串口：{exc}")
        return 2

    transcript = []
    ok = True
    try:
        for i, cmd in enumerate(seq):
            payload = cmd.encode("utf-8") if needs_ucs2(cmd) else cmd.encode("ascii", "ignore")
            ser.write(payload)
            ser.flush()
            if cmd.startswith('AT+CMGS'):
                # 等 ">" 输入提示符
                deadline = time.time() + timeout
                got = b""
                while time.time() < deadline:
                    chunk = ser.read(64)
                    if chunk:
                        got += chunk
                        if b">" in got:
                            break
                transcript.append(got.decode("utf-8", "replace"))
                if b">" not in got:
                    ok = False
                    print(f"  [X] 没等到输入提示符，回显：{got[:120]!r}")
                    break
                print("  收到 > 提示符")
                continue

            time.sleep(0.4)
            resp = ser.read(256).decode("utf-8", "replace")
            transcript.append(resp)
            status = "OK" if "OK" in resp.upper() else "?"
            print(f"  {i + 1}. {cmd.replace(chr(26), '<Ctrl-Z>')[:28]:30s} → {status}")

        # 等最终回执
        deadline = time.time() + timeout
        final = b""
        while time.time() < deadline:
            chunk = ser.read(128)
            if chunk:
                final += chunk
                if b"OK" in final or b"ERROR" in final:
                    break
        transcript.append(final.decode("utf-8", "replace"))
    finally:
        ser.close()

    text = "\n".join(transcript)
    sent, msg = parse_result(text)
    print(f"\n结果：{msg}")
    out = Path("data/sim_send.log")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(f"完整回显已存 {out}")
    return 0 if (ok and sent) else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="GSM 模块 AT 指令发送短信")
    ap.add_argument("--list", action="store_true", help="列出串口")
    ap.add_argument("--port", default="", help="如 COM3 或 /dev/ttyUSB0")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--to", default="", help="目标号码（含国家码，如 +15551234567）")
    ap.add_argument("--body", default="", help="短信正文")
    ap.add_argument("--dry-run", action="store_true", help="只打印 AT 序列")
    args = ap.parse_args()

    if args.list:
        return list_ports()
    if not args.port or not args.to or not args.body:
        ap.print_help()
        print("\n需要 --port、--to、--body（或 --list）")
        return 2
    return send(args.port, args.to, args.body, args.baud, dry_run=args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
