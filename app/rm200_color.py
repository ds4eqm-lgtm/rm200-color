#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RM200 측색계 (Pantone CAPSURE / X-Rite RM200 용, 한국어 안전판)
원본: slowsky-netizen/Rm200 (MIT), 기계 통신: raburton/rm200lib (AGPL-3.0)

탭: 측정 비교 / 내 팔레트 / 기계 정보 / 기계 안 파일(읽기) / 견본 책 /
    교정 / 기계 화면 / 실시간 미리보기
기계를 망가뜨릴 수 있는 쓰기·지우기 명령은 rm200_safe 에서 막습니다.
"""

import argparse
import datetime as dt
import json
import math
import re
import os
import struct
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, filedialog, simpledialog

import rm200_safe as rm
import rm200_sync as cloud
import rm200_update as upd
import xrite_sync as xs
rm.confirm = lambda t, x: messagebox.askyesno(t, x)

APP_VERSION = os.environ.get('RM200_APP_VERSION', '0.1')


def VL(v):
    """Ver 0.89 (2026-12-16 대표님): 판 이름은 늘 'Ver 0.89'처럼 (V 대문자·er 소문자·한 칸 띄움)"""
    v = re.sub(r'^\s*v(er)?\.?\s*', '', str(v or ''), flags=re.I)
    return f"Ver {v}" if v else ''

try:
    from PIL import Image, ImageTk, ImageCms
    HAS_PIL = True
except ImportError:
    HAS_PIL = False


# ==========================================================================
#  ПАРАМЕТРЫ
# ==========================================================================

RECORD_SIZE     = 0x5158
HEADER_SIZE     = 0x0
VALID_ID        = 0x21B76F30

USB_RETRIES     = 5
USB_DELAY       = 2.0
POST_MEAS_PAUSE = 2.0
POLL_INTERVAL   = 1.0

MAX_AGE_SECONDS = 300

REBOOT_TIMEOUT  = 5.0
RECONNECT_MAX   = 15
RECONNECT_DELAY = 2.0

DEFAULT_UNLOCK_PASSWORD = '873gwe31xah1'

PALETTES_FILE = os.environ.get('RM200_PALETTES') or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), 'palettes.json'
)

PSEUDO_CMYK = 'CMYK (기본 내장)'

AP_LABELS = ['0  작게 2mm', '1  중간 4mm', '2  크게 8mm·자동']


# ==========================================================================
#  БЕЗОПАСНЫЕ ВЫЗОВЫ
# ==========================================================================

USB_ERROR_HINTS = (
    'usb', 'device', 'timeout', 'broken', 'pipe',
    'disconnected', 'reset', 'libusb', 'input/output',
)


# ---- Ver 0.35: USB 드라이버 바꾸기는 RM200(0765:6001)에만 ----
# 0.26~0.34 의 Zadig 창이 RM200이 아닌 장치(마우스, 블루투스 동글)를 골라 WinUSB 로 바꿔 버린 일이 있었음.
RM200_ID = 'USB\\VID_0765&PID_6001'


def _ps(cmd, timeout=40):
    """PowerShell 한 줄 실행(창 없이). 출력 글자 또는 None."""
    if os.name != 'nt':
        return None
    import subprocess
    try:
        r = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', cmd],
                           capture_output=True, timeout=timeout,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return r.stdout.decode('utf-8', 'replace')
    except Exception:
        return None


def rm200_driver_state():
    """'absent'(안 꽂힘) / 'winusb'(이미 맞음) / 'need'(바꿔야 함) / 'unknown'."""
    out = _ps("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
              "$d = Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like '" + RM200_ID + "*' }; "
              "if (-not $d) { 'ABSENT' } else { foreach ($x in $d) { "
              "$s = (Get-PnpDeviceProperty -InstanceId $x.InstanceId -KeyName DEVPKEY_Device_Service).Data; "
              "'SVC=' + $s } }")
    if out is None:
        return 'unknown'
    if 'ABSENT' in out:
        return 'absent'
    if 'SVC=' not in out:
        return 'unknown'
    return 'winusb' if 'winusb' in out.lower() else 'need'


def wrong_winusb_devices():
    """Zadig(libwdi)이 깐 드라이버 중 RM200이 아닌 장치 목록 [{'id','name','inf'}]. 윈도우가 아니면 []."""
    out = _ps("[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
              "Get-CimInstance Win32_PnPSignedDriver | Where-Object { $_.DriverProviderName -eq 'libwdi' "
              "-and $_.DeviceID -and $_.DeviceID -notlike '" + RM200_ID + "*' } | "
              "ForEach-Object { 'DEV|' + $_.DeviceID + '|' + $_.InfName + '|' + $_.DeviceName }")
    devs = []
    for line in (out or '').splitlines():
        parts = line.strip().split('|', 3)
        if len(parts) == 4 and parts[0] == 'DEV' and not parts[1].upper().startswith(RM200_ID):
            devs.append({'id': parts[1], 'inf': parts[2], 'name': parts[3] or parts[1]})
    return devs


def restore_wrong_devices(devs):
    """관리자 허락 창을 띄워, 잘못 바뀐 장치의 Zadig 드라이버를 지우고 윈도우 기본 드라이버로 다시 잡게 함."""
    if os.name != 'nt' or not devs:
        return False
    import base64, ctypes
    lines = []
    for d in devs:
        if d['id'].upper().startswith(RM200_ID):
            continue
        did = d['id'].replace("'", "''")
        lines.append(f"pnputil /remove-device '{did}'")
        inf = d.get('inf') or ''
        if inf.lower().startswith('oem') and inf.lower().endswith('.inf'):
            lines.append(f"pnputil /delete-driver {inf} /uninstall /force")
    if not lines:
        return False
    lines.append("Start-Sleep -Seconds 2; pnputil /scan-devices")
    enc = base64.b64encode('; '.join(lines).encode('utf-16le')).decode('ascii')
    try:
        r = ctypes.windll.shell32.ShellExecuteW(None, 'runas', 'powershell.exe',
                                                f'-NoProfile -WindowStyle Hidden -EncodedCommand {enc}', None, 0)
        return int(r) > 32
    except Exception:
        return False


def _is_usb_error(exc):
    msg = str(exc).lower()
    return any(h in msg for h in USB_ERROR_HINTS)


def safe_command(func, *args, retries=USB_RETRIES, delay=USB_DELAY, **kwargs):
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            return func(*args, **kwargs)
        except Exception as e:
            last_exc = e
            if not _is_usb_error(e):
                raise
            time.sleep(delay)
            try:
                with rm.LOCK:     # Ver 0.33: 다른 일이 통신하는 도중에 통로를 끊지 않게
                    rm.Connect()  # (Connect 가 먼저 닫고 다시 엶)
            except Exception:
                time.sleep(delay)
    raise RuntimeError(f"{retries}번 시도했지만 명령이 실행되지 않았습니다: {last_exc}")


def try_call(func, *args, **kwargs):
    if func is None:
        return False, RuntimeError("이 기능은 지원하지 않습니다")
    try:
        return True, func(*args, **kwargs)
    except Exception as e:
        return False, e


def _call_with_timeout(func, timeout, *args, **kwargs):
    result = {'ok': False, 'exc': None}

    def target():
        try:
            func(*args, **kwargs)
            result['ok'] = True
        except Exception as e:
            result['exc'] = e

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return False, TimeoutError("timeout")
    return result['ok'], result['exc']


# ==========================================================================
#  ПАРСЕР MeasDataV05.dat
# ==========================================================================

def _u16(b, o): return struct.unpack_from('<H', b, o)[0]
def _u32(b, o): return struct.unpack_from('<I', b, o)[0]
def _f32(b, o): return struct.unpack_from('<f', b, o)[0]


def _str_utf16(b, o, max_len):
    end = o
    lim = min(o + max_len, len(b))
    while end + 1 < lim:
        if b[end] == 0 and b[end + 1] == 0:
            break
        end += 2
    return b[o:end].decode('utf-16-le', errors='replace')


def _str_ascii(b, o, max_len):
    end = o
    lim = min(o + max_len, len(b))
    while end < lim and b[end] != 0:
        end += 1
    return b[o:end].decode('ascii', errors='replace')


def _datetime_valid(rec):
    try:
        year   = _u16(rec, 0x08)
        month  = rec[0x0A]
        day    = rec[0x0B]
        hour   = rec[0x0C]
        minute = rec[0x0D]
        second = rec[0x0E]
    except Exception:
        return False
    return (2000 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31
            and hour <= 23 and minute <= 59 and second <= 59)


def _parse_record(rec):
    return {
        'datetime':   (f"{_u16(rec, 0x08):04d}-"
                       f"{rec[0x0A]:02d}-{rec[0x0B]:02d} "
                       f"{rec[0x0C]:02d}:{rec[0x0D]:02d}:{rec[0x0E]:02d}"),
        'id':         _u32(rec, 0x0010),
        'counter':    _u32(rec, 0x0014),
        'name':       _str_utf16(rec, 0x00A4, 0x3C).strip(),
        'fandeck':    _str_ascii(rec, 0x00E0, 0x28).strip(),
        'sample_lab': (_f32(rec, 0x01DC),
                       _f32(rec, 0x01E0),
                       _f32(rec, 0x01E4)),
        'sample_xyz': (_f32(rec, 0x01E8),
                       _f32(rec, 0x01EC),
                       _f32(rec, 0x01F0)),
    }


def parse_measdata(data):
    n = len(data)
    if n < RECORD_SIZE:
        return []
    records = []
    pos = HEADER_SIZE
    while pos + RECORD_SIZE <= n:
        rec = data[pos:pos + RECORD_SIZE]
        if _datetime_valid(rec):
            try:
                r = _parse_record(rec)
                r['offset'] = pos
                records.append(r)
            except struct.error:
                pass
        pos += RECORD_SIZE
    return records


# ---- Ver 0.18: 기계 화면(176x220, RGB565)에서 주황 경고 창 찾기 ----
LCD_W, LCD_H = 176, 220


def lcd_pixels(body):
    px = []
    for i in range(0, LCD_W * LCD_H * 2, 2):
        v = body[i] | (body[i + 1] << 8)
        px.append((((v >> 11) & 31) * 255 // 31, ((v >> 5) & 63) * 255 // 63, (v & 31) * 255 // 31))
    return px


def lcd_image(body):
    im = Image.new('RGB', (LCD_W, LCD_H))
    im.putdata(lcd_pixels(body))
    return im


def lcd_has_alert(body):
    """경고·오류 창: 화면 너비 거의 가득한 주황 띠(6~60줄) + 어두운 본문."""
    if not body or len(body) < LCD_W * LCD_H * 2:
        return False
    px = lcd_pixels(body)
    band = best = dark = 0
    for y in range(LCD_H):
        row = px[y * LCD_W:(y + 1) * LCD_W]
        org = sum(1 for r, g, b in row if r > 200 and 60 < g < 190 and b < 90)
        if org >= LCD_W * 0.7:
            band += 1
            best = max(best, band)
        else:
            band = 0
        if sum(r + g + b for r, g, b in row) / (3 * LCD_W) < 90:
            dark += 1
    return 6 <= best <= 60 and dark >= 15


def newest_record(records):
    if not records:
        return None
    return sorted(records, key=lambda r: (r['datetime'], r['counter']))[-1]


def record_age_seconds(rec):
    try:
        t = dt.datetime.strptime(rec['datetime'], "%Y-%m-%d %H:%M:%S")
        return (dt.datetime.now() - t).total_seconds()
    except Exception:
        return None


def format_age(sec):
    if sec is None:
        return "?"
    if sec < 60:
        return f"{int(sec)}초 전"
    if sec < 3600:
        return f"{int(sec / 60)}분 전"
    return f"{sec / 3600:.1f}시간 전"


# ==========================================================================
#  ЦВЕТОВЫЕ ПРЕОБРАЗОВАНИЯ
# ==========================================================================

def lab_to_rgb(L, a, b):
    fy = (L + 16) / 116
    fx = a / 500 + fy
    fz = fy - b / 200

    def f_inv(t):
        return t ** 3 if t > 6 / 29 else 3 * (6 / 29) ** 2 * (t - 4 / 29)

    X = 0.95047 * f_inv(fx)
    Y = 1.00000 * f_inv(fy)
    Z = 1.08883 * f_inv(fz)

    r  =  3.2406 * X - 1.5372 * Y - 0.4986 * Z
    g  = -0.9689 * X + 1.8758 * Y + 0.0415 * Z
    b_ =  0.0557 * X - 0.2040 * Y + 1.0570 * Z

    def gamma(c):
        c = max(0.0, min(1.0, c))
        return 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055

    return (int(round(gamma(r)  * 255)),
            int(round(gamma(g)  * 255)),
            int(round(gamma(b_) * 255)))


def de2000(l1, a1, b1, l2, a2, b2):
    C1 = math.hypot(a1, b1); C2 = math.hypot(a2, b2); Cb = (C1 + C2) / 2
    G = 0.5 * (1 - math.sqrt(Cb ** 7 / (Cb ** 7 + 25 ** 7)))
    a1p = (1 + G) * a1; a2p = (1 + G) * a2
    C1p = math.hypot(a1p, b1); C2p = math.hypot(a2p, b2)
    h1 = math.degrees(math.atan2(b1, a1p)) % 360 if C1p else 0.0
    h2 = math.degrees(math.atan2(b2, a2p)) % 360 if C2p else 0.0
    dL = l2 - l1; dC = C2p - C1p
    dh = h2 - h1
    if C1p * C2p == 0:
        dh = 0
    elif dh > 180:
        dh -= 360
    elif dh < -180:
        dh += 360
    dH = 2 * math.sqrt(C1p * C2p) * math.sin(math.radians(dh / 2))
    Lb = (l1 + l2) / 2; Cbp = (C1p + C2p) / 2
    if C1p * C2p == 0:
        hb = h1 + h2
    elif abs(h1 - h2) <= 180:
        hb = (h1 + h2) / 2
    else:
        hb = (h1 + h2 + 360) / 2 if h1 + h2 < 360 else (h1 + h2 - 360) / 2
    T = (1 - 0.17 * math.cos(math.radians(hb - 30)) + 0.24 * math.cos(math.radians(2 * hb))
         + 0.32 * math.cos(math.radians(3 * hb + 6)) - 0.20 * math.cos(math.radians(4 * hb - 63)))
    SL = 1 + 0.015 * (Lb - 50) ** 2 / math.sqrt(20 + (Lb - 50) ** 2)
    SC = 1 + 0.045 * Cbp; SH = 1 + 0.015 * Cbp * T
    dt_ = 30 * math.exp(-((hb - 275) / 25) ** 2)
    RC = 2 * math.sqrt(Cbp ** 7 / (Cbp ** 7 + 25 ** 7)); RT = -math.sin(math.radians(2 * dt_)) * RC
    return math.sqrt((dL / SL) ** 2 + (dC / SC) ** 2 + (dH / SH) ** 2 + RT * (dC / SC) * (dH / SH))


_PANTONE = None


def pantone_decks():
    """엑스라이트 서버의 공식 팬톤 팬덱(pantone_fandecks.json)을 읽음."""
    global _PANTONE
    if _PANTONE is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'pantone_fandecks.json')
        try:
            with open(path, encoding='utf-8') as f:
                _PANTONE = json.load(f)['decks']
        except Exception:
            _PANTONE = []
        try:
            upath = os.path.join(os.path.dirname(PALETTES_FILE), 'pantone_update.json')
            with open(upath, encoding='utf-8') as f:
                for nd in json.load(f).get('decks', []):
                    for i, d in enumerate(_PANTONE):
                        if d['sku'] == nd['sku']:
                            _PANTONE[i] = nd
                            break
                    else:
                        _PANTONE.append(nd)
        except Exception:
            pass
    return _PANTONE


PANTONE_PREFIX = '팬톤: '


def srgb_to_lab(r, g, b):
    """sRGB 0..255 -> CIE Lab (D65)."""
    def srgb_to_linear(c):
        c = c / 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    rl = srgb_to_linear(r)
    gl = srgb_to_linear(g)
    bl = srgb_to_linear(b)

    X = rl * 0.4124 + gl * 0.3576 + bl * 0.1805
    Y = rl * 0.2126 + gl * 0.7152 + bl * 0.0722
    Z = rl * 0.0193 + gl * 0.1192 + bl * 0.9505

    Xn, Yn, Zn = 0.95047, 1.00000, 1.08883

    def f(t):
        return t ** (1 / 3) if t > (6 / 29) ** 3 else t / (3 * (6 / 29) ** 2) + 4 / 29

    fx = f(X / Xn)
    fy = f(Y / Yn)
    fz = f(Z / Zn)

    L = 116 * fy - 16
    a = 500 * (fx - fy)
    b_ = 200 * (fy - fz)
    return (L, a, b_)


def cmyk_to_lab(c, m, y, k):
    """
    단순 CMYK -> Lab 변환: 프린터 ICC 프로필이 없으면 대략값입니다.
    c,m,y,k 는 0..100.
    """
    c = c / 100.0
    m = m / 100.0
    y = y / 100.0
    k = k / 100.0
    r = 255.0 * (1 - c) * (1 - k)
    g = 255.0 * (1 - m) * (1 - k)
    b = 255.0 * (1 - y) * (1 - k)
    return srgb_to_lab(r, g, b)


def lab_to_cmyk_heuristic(L, a, b):
    C = 50.0 - 0.5 * a - 0.3 * b
    M = 50.0 + 0.6 * a
    Y = 50.0 + 0.6 * b
    K = max(0.0, 100.0 - L)
    return (C, M, Y, K)


def lab_to_cmyk_icc(L, a, b, icc_path):
    if not HAS_PIL:
        raise RuntimeError("Pillow(그림 부품)가 없습니다")
    Lp = int(round(max(0, min(100, L)) * 255 / 100))
    ap = int(round(max(0, min(255, a + 128))))
    bp = int(round(max(0, min(255, b + 128))))
    img = Image.new("LAB", (1, 1), (Lp, ap, bp))
    lab_p  = ImageCms.createProfile("LAB")
    cmyk_p = ImageCms.getOpenProfile(icc_path)
    tr = ImageCms.buildTransform(lab_p, cmyk_p, "LAB", "CMYK",
                                 renderingIntent=ImageCms.Intent.PERCEPTUAL)
    c, m, y, k = ImageCms.applyTransform(img, tr).getpixel((0, 0))
    return (c / 2.55, m / 2.55, y / 2.55, k / 2.55)


# ==========================================================================
#  СРАВНЕНИЕ: CMYK и палитра
# ==========================================================================

def format_correction(dc, dm, dy, dk, thr=1.0):
    parts = []

    def add(name, val):
        if abs(val) < thr:
            parts.append(f"{name} 그대로")
        elif val > 0:
            parts.append(f"{name} {abs(val):.0f}% 더")
        else:
            parts.append(f"{name} {abs(val):.0f}% 덜")

    add("Cyan", dc)
    add("Magenta", dm)
    add("Yellow", dy)
    add("Black", dk)
    return "보정: " + ", ".join(parts) + "."


def format_result_cmyk(ref_lab, sample_lab, icc_path=None, threshold=1.0):
    Lr, ar, br = ref_lab
    Ls, as_, bs = sample_lab
    dL, da, db = Lr - Ls, ar - as_, br - bs
    dE = (dL ** 2 + da ** 2 + db ** 2) ** 0.5

    lines = []
    lines.append(f"기준색:   L*={Lr:8.3f}  a*={ar:8.3f}  b*={br:8.3f}")
    lines.append(f"비교색:   L*={Ls:8.3f}  a*={as_:8.3f}  b*={bs:8.3f}")
    lines.append(f"ΔL*={dL:+.3f}  Δa*={da:+.3f}  Δb*={db:+.3f}  ΔE76={dE:.3f}")
    lines.append("")

    if icc_path:
        try:
            Cr, Mr, Yr, Kr = lab_to_cmyk_icc(Lr, ar, br, icc_path)
            Cs, Ms, Ys, Ks = lab_to_cmyk_icc(Ls, as_, bs, icc_path)
            lines.append("ICC 프로필로 계산했습니다.")
        except Exception as e:
            lines.append(f"ICC 오류: {e}. 어림 계산으로 바꿉니다.")
            Cr, Mr, Yr, Kr = lab_to_cmyk_heuristic(Lr, ar, br)
            Cs, Ms, Ys, Ks = lab_to_cmyk_heuristic(Ls, as_, bs)
    else:
        Cr, Mr, Yr, Kr = lab_to_cmyk_heuristic(Lr, ar, br)
        Cs, Ms, Ys, Ks = lab_to_cmyk_heuristic(Ls, as_, bs)
        lines.append("어림 계산입니다(ICC 프로필 없음).")

    dc, dm, dy, dk = Cr - Cs, Mr - Ms, Yr - Ys, Kr - Ks

    lines.append(f"기준색 CMYK: C={Cr:6.2f} M={Mr:6.2f} Y={Yr:6.2f} K={Kr:6.2f}")
    lines.append(f"비교색 CMYK: C={Cs:6.2f} M={Ms:6.2f} Y={Ys:6.2f} K={Ks:6.2f}")
    lines.append(f"ΔCMYK:       ΔC={dc:+6.2f} ΔM={dm:+6.2f} ΔY={dy:+6.2f} ΔK={dk:+6.2f}")
    lines.append("")
    lines.append(format_correction(dc, dm, dy, dk, threshold))
    return "\n".join(lines)


def propose_palette_mix(target_lab, entries, n_max):
    """
    (색, 비율) 목록을 돌려준다: 기준색에 가까워지도록
    팔레트에서 가장 가까운 N 개 색을 섞는 제안.
    """
    if not entries:
        return []

    dists = []
    for e in entries:
        L, a, b = e['lab']
        d = math.sqrt((L - target_lab[0]) ** 2 +
                      (a - target_lab[1]) ** 2 +
                      (b - target_lab[2]) ** 2)
        dists.append((d, e))
    dists.sort(key=lambda x: x[0])

    top = dists[:max(1, n_max)]
    if len(top) == 1:
        return [(top[0][1], 100.0)]

    eps = 0.5
    weights = [1.0 / ((d + eps) ** 2) for d, _ in top]
    total = sum(weights)
    probs = [w / total * 100.0 for w in weights]

    # отбрасываем доли меньше 0.1%, перераспределяем
    probs = [p if p >= 0.1 else 0.0 for p in probs]
    s = sum(probs)
    if s <= 0:
        probs = [100.0 / len(top)] * len(top)
    else:
        probs = [p / s * 100.0 for p in probs]

    result = []
    for (d, e), p in zip(top, probs):
        if p > 0:
            result.append((e, p))
    return result


def format_result_palette(ref_lab, sample_lab, palette_name, mix):
    Lr, ar, br = ref_lab
    Ls, as_, bs = sample_lab
    dE = math.sqrt((Lr - Ls) ** 2 + (ar - as_) ** 2 + (br - bs) ** 2)

    lines = []
    lines.append(f"팔레트:  {palette_name}")
    lines.append(f"기준색:   L*={Lr:8.3f}  a*={ar:8.3f}  b*={br:8.3f}")
    lines.append(f"비교색:   L*={Ls:8.3f}  a*={as_:8.3f}  b*={bs:8.3f}  "
                 f"ΔE(기준-비교)={dE:.3f}")
    lines.append("")

    if not mix:
        lines.append("섞을 색을 찾지 못했습니다(자료 없음).")
        return "\n".join(lines)

    # проверим, насколько микс близок к эталону
    Lm = sum(e['lab'][0] * p / 100.0 for e, p in mix)
    am = sum(e['lab'][1] * p / 100.0 for e, p in mix)
    bm = sum(e['lab'][2] * p / 100.0 for e, p in mix)
    dEm = math.sqrt((Lr - Lm) ** 2 + (ar - am) ** 2 + (br - bm) ** 2)

    lines.append(f"기준색에 가까워지는 섞기 제안:")
    for e, p in mix:
        L, a, b = e['lab']
        lines.append(f"  {p:6.2f}%  {e['name']:24}  "
                     f"(L={L:7.3f} a={a:7.3f} b={b:7.3f})")
    lines.append("")
    lines.append(f"섞은 결과 색: L*={Lm:.3f} a*={am:.3f} b*={bm:.3f}")
    lines.append(f"ΔE 섞은 색 ↔ 기준색: {dEm:.3f}")
    return "\n".join(lines)


# ==========================================================================
#  ГЛАВНОЕ ОКНО
# ==========================================================================

# ==========================================================================
# Ver 0.76 (지침 32, 2026-12-04 대표님): 단추·칸 설명은 마우스를 5초 가만히 올려 두어야 뜬다.
#   설명 창 = [📋 복사] [오늘 더 이상 보지 않기] [✕ 닫기], 위 띠를 끌면 그 자리에 고정, 저절로 닫히지 않음
# ==========================================================================
TIP5_TEXT = [  # (단추 글자 시작, 설명)
    ("⟳ 업데이트", "지금 바로 새 판이 있는지 확인합니다. 새 판이 있으면 ① 새 판 받기 N% → ② 설치 N% 뒤 저절로 다시 켜지고, 없으면 '최신판입니다'라고 알려 드립니다.\n누르지 않아도 켤 때 저절로 확인합니다. 측정 기록·설정은 그대로 남습니다."),
    ("📌 바탕화면 바로가기", "바탕화면 바로가기를 만듭니다. '설치하시겠습니까?'를 묻고 이어서 네 가지를 체크로 고릅니다:\n· 컴퓨터 켤 때 같이 시작\n· 시작 화면 고정\n· 작업 표시줄 고정\n· 바탕화면 바로가기\n이미 있으면 새 아이콘으로 바꿀지 묻습니다."),
    ("경고 보기", "기계나 연결에 문제가 있을 때 그 내용을 자세히 봅니다."),
    ("USB 다시 연결", "RM200 측색계와 USB 연결을 끊었다가 다시 잇습니다. 기계가 대답하지 않을 때 누르세요."),
    ("교정하기", "기계 교정(흰색 기준 맞추기)을 합니다. 교정 기간이 지나면 측정값이 틀어질 수 있습니다. 화면 안내대로 하세요."),
    ("팬덱 새 판 확인", "기계에 든 팬톤 견본책(팬덱) 자료가 새 판이 있는지 확인합니다."),
    ("계산하기", "고른 두 색의 차이(ΔE)를 계산합니다. 1 이하면 합격, 3 이상이면 불합격이 기본입니다 (바꿀 수 있음)."),
    ("기계에서 최근 2개 가져오기", "기계로 마지막에 잰 두 색을 가져와 양쪽 칸에 넣습니다."),
    ("RM200 다시 연결", "RM200 측색계를 다시 연결합니다."),
    ("측정", "기계에 측정 명령을 보냅니다. 기계 끝을 재려는 물건에 대고 누르세요."),
    ("가져오기", "기계에서 마지막으로 잰 색을 가져옵니다."),
    ("우리 물건에서 찾기", "잰 색과 가장 가까운 우리 회사 물건(데코타일 등)을 찾습니다."),
    ("팬톤에서 찾기", "잰 색과 가장 가까운 팬톤 색을 1~5위로 찾습니다."),
    ("팔레트 추가", "색을 모아 둘 새 팔레트를 만듭니다."),
    ("자식 폴더 추가", "고른 팔레트 안에 폴더를 하나 더 만듭니다."),
    ("이름 바꾸기", "고른 팔레트(폴더) 이름을 바꿉니다."),
    ("새 색 측정해 넣기", "기계로 새로 잰 색을 이 팔레트에 넣습니다."),
    ("직접 입력", "L*a*b* 값을 손으로 적어 색을 넣습니다."),
    ("색 복사", "고른 색의 값을 복사합니다. 엑셀·카톡에 붙여넣을 수 있습니다."),
    ("출장에서 잰 색", "출장 때 기계에 저장해 둔 색들을 한꺼번에 불러옵니다."),
    ("모두 읽기", "기계 정보(배터리·온도·설정값 등)를 모두 읽어 옵니다."),
    ("지금 시각으로 맞추기", "기계 시계를 이 PC 시각으로 맞춥니다."),
    ("목록 새로 고침", "목록을 다시 읽어 옵니다."),
    ("고른 팬덱 켜기", "고른 팬톤 견본책을 기계에서 찾기 대상으로 켭니다."),
    ("고른 팬덱 끄기", "고른 팬톤 견본책을 찾기 대상에서 뺍니다."),
    ("교정 상태 보기", "마지막 교정 날짜와 상태를 봅니다."),
    ("닫기", "이 창을 닫습니다."),
]



# ---- Ver 0.88 공통 업데이트 깜빡임 (공통_업데이트깜빡임/updblink_tk.py 그대로) ----
class UpdBlink:
    RED, YEL, WHITE, DARK = '#e53935', '#ffd54a', '#ffffff', '#17211c'

    def __init__(self, root, btn, base_text="⟳ 업데이트", bg=None, fg=None, status=None):
        self.root, self.btn, self.base = root, btn, base_text
        self.bg = bg or btn.cget('bg')
        self.fg = fg or btn.cget('fg')
        self.status = status          # 하단 글줄에 까닭을 보일 함수(선택)
        self.ver, self.why, self.phase, self.job = '', '', False, None

    def on(self, ver, why=''):
        self.ver, self.why = str(ver or ''), why or ''
        try:
            self.btn.config(text=f"{self.base}  (새 판 {VL(self.ver)})" if self.ver else self.base)
        except Exception:
            return
        if self.status and self.why:
            try:
                self.status(f"새 판 {VL(self.ver)}이(가) 나왔습니다. {self.why}")
            except Exception:
                pass
        if self.job is None:
            self._tick()

    def off(self):
        if self.job is not None:
            try:
                self.root.after_cancel(self.job)
            except Exception:
                pass
        self.job, self.ver, self.why = None, '', ''
        try:
            self.btn.config(text=self.base, bg=self.bg, fg=self.fg)
        except Exception:
            pass

    def is_on(self):
        return self.job is not None

    def _tick(self):
        self.phase = not self.phase
        try:
            if self.phase:
                self.btn.config(bg=self.RED, fg=self.WHITE)
            else:
                self.btn.config(bg=self.YEL, fg=self.DARK)
        except Exception:
            self.job = None
            return
        self.job = self.root.after(500, self._tick)


class Tip5Tk:
    DWELL = 5000

    def __init__(self, root, key='rm200'):
        self.root = root; self.cur = None; self.job = None; self.pos = (0, 0); self.win = None; self.pinned = False
        self.off = os.path.join(os.environ.get('LOCALAPPDATA') or os.path.expanduser('~'), 'tip5_%s.txt' % key)
        root.bind_all('<Enter>', self._arm, add='+'); root.bind_all('<Motion>', self._move, add='+')
        root.bind_all('<Leave>', self._leave, add='+'); root.bind_all('<ButtonPress>', self._stop, add='+')
        root.bind_all('<Key>', self._stop, add='+')

    def _dayoff(self):
        try:
            with open(self.off, encoding='utf-8') as f: return f.read().strip() == dt.date.today().isoformat()
        except Exception: return False

    def _text(self, w):
        t = getattr(w, 'tip5', None)
        if t: return t
        try: lbl = str(w.cget('text')).replace('\n', ' ').strip()
        except Exception: lbl = ''
        cls = w.winfo_class()
        if lbl:
            for k, v in TIP5_TEXT:
                if lbl.startswith(k): return v
            if cls in ('Button', 'TButton'): return '[%s] 단추입니다. 누르면 "%s" 일을 합니다.' % (lbl[:40], lbl[:40])
            if cls in ('Checkbutton', 'TCheckbutton'): return '[%s] 체크 칸입니다. 누르면 켜지고 다시 누르면 꺼집니다.' % lbl[:40]
            if cls in ('Radiobutton', 'TRadiobutton'): return '[%s] 고르기 단추입니다. 여러 개 가운데 하나를 고릅니다.' % lbl[:40]
            return None
        if cls in ('Entry', 'TEntry', 'Spinbox', 'TSpinbox'): return '글자나 숫자를 적는 칸입니다. 눌러서 적으세요.'
        if cls in ('TCombobox',): return '고르기 칸입니다. 눌러서 목록에서 하나를 고르세요.'
        return None

    def _arm(self, e):
        w = e.widget
        if not hasattr(w, 'winfo_class') or (self.win and str(w).startswith(str(self.win))): return
        self.cur = w; self.pos = (e.x_root, e.y_root); self._restart()

    def _move(self, e):
        if e.widget is not self.cur: return self._arm(e)
        if abs(e.x_root - self.pos[0]) + abs(e.y_root - self.pos[1]) > 6:
            self.pos = (e.x_root, e.y_root); self._restart()

    def _restart(self):
        if self.job: self.root.after_cancel(self.job); self.job = None
        if self._dayoff(): return
        self.job = self.root.after(self.DWELL, self._fire)

    def _leave(self, e):
        if e.widget is self.cur: self._stop()

    def _stop(self, e=None):
        if self.job: self.root.after_cancel(self.job); self.job = None

    def _fire(self):
        self.job = None; w = self.cur
        try:
            if not w or not w.winfo_exists(): return
        except Exception: return
        t = self._text(w)
        if t: self.show(t, self.pos)

    def close(self):
        self.pinned = False
        if self.win:
            try: self.win.destroy()
            except Exception: pass
        self.win = None

    def show(self, text, pos):
        keep = None
        if self.win and self.pinned:
            keep = (self.win.winfo_x(), self.win.winfo_y())
        self.close()
        w = self.win = tk.Toplevel(self.root); w.overrideredirect(True); w.attributes('-topmost', True)
        bg = '#102a43'; w.configure(bg=bg)
        head = tk.Label(w, text='⠿ 끌어서 옮기면 그 자리에 고정됩니다', bg=bg, fg='#9fb3c8', font=('Malgun Gothic', 8), cursor='fleur')
        head.pack(fill=tk.X, pady=(4, 0))
        tk.Label(w, text=text, bg=bg, fg='white', font=('Malgun Gothic', 10), justify=tk.LEFT, wraplength=420, anchor='w').pack(fill=tk.X, padx=12, pady=(2, 2))
        st = tk.Label(w, text='[닫기]를 누를 때까지 떠 있습니다', bg=bg, fg='#cfe3ff', font=('Malgun Gothic', 8), anchor='w'); st.pack(fill=tk.X, padx=12)
        bar = tk.Frame(w, bg=bg); bar.pack(fill=tk.X, padx=8, pady=(6, 8))
        def day():
            try:
                with open(self.off, 'w', encoding='utf-8') as f: f.write(dt.date.today().isoformat())
            except Exception: pass
            self.close()
        def cp():
            try: self.root.clipboard_clear(); self.root.clipboard_append(text); st.config(text='설명을 복사했습니다')
            except Exception: pass
        tk.Button(bar, text='✕ 닫기', command=self.close, bg='white', fg=bg, font=('Malgun Gothic', 9, 'bold'), relief=tk.FLAT, padx=8).pack(side=tk.RIGHT, padx=3)
        tk.Button(bar, text='오늘 더 이상 보지 않기', command=day, bg='#334e68', fg='white', font=('Malgun Gothic', 9, 'bold'), relief=tk.FLAT, padx=8).pack(side=tk.RIGHT, padx=3)
        tk.Button(bar, text='📋 복사', command=cp, bg='#334e68', fg='white', font=('Malgun Gothic', 9, 'bold'), relief=tk.FLAT, padx=8).pack(side=tk.RIGHT, padx=3)
        drag = {}
        def d0(e): drag['x'], drag['y'] = e.x, e.y
        def d1(e):
            w.geometry('+%d+%d' % (w.winfo_x() + e.x - drag.get('x', 0), w.winfo_y() + e.y - drag.get('y', 0)))
            self.pinned = True; st.config(text='📌 고정됨 · [닫기]를 누를 때까지 떠 있습니다')
        head.bind('<ButtonPress-1>', d0); head.bind('<B1-Motion>', d1)
        w.update_idletasks()
        if keep:
            x, y = keep; self.pinned = True
        else:
            sw, sh = w.winfo_screenwidth(), w.winfo_screenheight(); ww, wh = w.winfo_reqwidth(), w.winfo_reqheight()
            x = max(4, min(sw - ww - 4, pos[0] - 20)); y = pos[1] + 22
            if y + wh > sh - 40: y = max(4, pos[1] - wh - 12)
        w.geometry('+%d+%d' % (x, y))



# ---- BTNPLACE_TK 공통 단추 자리 키 (2026-12-24, 대표님 모든 프로그램, tkinter판) ----
# Esc = 맨 위 창(Toplevel)의 [닫기](창 ✕와 같은 일, 저장 안 함 경고가 있으면 먼저 물음), Ctrl+S = 그 창의 [💾 저장] 단추.
# 쓰는 법: 프로그램 맨 처음 창(root)을 만든 뒤 bp_keys(root) 한 번.  자리 기준: 창 아래 줄 [지우기 등](왼쪽) … [💾 저장] [닫기](맨 오른쪽).
def bp_keys(root):
    import tkinter as tk
    def top_of(e):
        try:
            w = e.widget.winfo_toplevel()
        except Exception:
            return None
        return w if w is not root and w.winfo_exists() else None
    def esc(e):
        w = top_of(e)
        if not w:
            return
        try:
            h = w.protocol('WM_DELETE_WINDOW')
            if h:
                w.tk.call(h)
            else:
                w.destroy()
        except Exception:
            pass
    def find_save(w):
        st = [w]
        while st:
            x = st.pop()
            for c in x.winfo_children():
                st.append(c)
                try:
                    t = str(c.cget('text'))
                except Exception:
                    continue
                if isinstance(c, (tk.Button,)) or c.winfo_class() in ('TButton', 'Button'):
                    if ('저장' in t or t.strip() in ('적용', '확인하고 저장')) and not any(k in t for k in ('하지 않고', '저장 안', '...', '…', 'PC로', '파일', '사진', '엑셀')):
                        if str(c.cget('state')) != 'disabled':
                            return c
        return None
    def ctrl_s(e):
        w = top_of(e)
        b = find_save(w) if w else None
        if b:
            b.invoke()
            return 'break'
    root.bind_all('<Escape>', esc, add='+')
    root.bind_all('<Control-s>', ctrl_s, add='+')
    root.bind_all('<Control-S>', ctrl_s, add='+')
# ---- BTNPLACE_TK 끝 ----


class AdvisorApp(tk.Tk):

    def __init__(self, aperture=2, icc=None, timeout=25.0, threshold=1.0,
                 reboot_after=False, reconnect_after=False):
        super().__init__()
        self.title(f"RM200 측색계 Ver {APP_VERSION}  (Pantone CAPSURE)")
        self.tip5 = Tip5Tk(self)  # Ver 0.76 (지침 32): 설명은 마우스 5초 머무름
        self.geometry("1220x920")
        self.minsize(1000, 720)

        self.aperture        = aperture
        self.icc             = icc
        self.timeout         = timeout
        self.threshold       = threshold
        self.reboot_after    = reboot_after
        self.reconnect_after = reconnect_after

        self.connected = False
        self.busy      = False

        self.device_info = {'fw': None, 'sn': None, 'count': None,
                            'dev_time': None}

        self.state_data = {
            'ref': {'title': '기준색',  'measurements': []},
            'smp': {'title': '비교색', 'measurements': []},
        }
        self.widgets = {'ref': {}, 'smp': {}}

        # Палитры:  name -> {'entries': [{'name': str, 'lab': (L,a,b)}, ...]}
        self.palettes = {}
        self._load_palettes()

        # Live preview
        self.preview_running = False
        self.preview_after_id = None

        self._build_menu()
        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(100, self._connect_async)
        self.after(1500, self._cloud_start)          # Ver 0.26 공용 저장소
        self.after(6000, self._upd_start)            # Ver 0.26 깃허브 새 판
        self.after(2500, self._install_first_ask)    # Ver 0.26 처음 PC면 설치 묻기
        self.after(4000, self._wrong_check)          # Ver 0.35 잘못 바뀐 USB 장치 찾기
        if getattr(self, '_pal_load_error', None):
            self.after(500, lambda: messagebox.showwarning("내 팔레트", self._pal_load_error))

    # ----------------------------------------------------------------- Палитры (load/save)

    def _load_palettes(self):
        self.palettes = {}
        if os.path.exists(PALETTES_FILE):
            try:
                with open(PALETTES_FILE, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                for p in data.get('palettes', []):
                    name = p.get('name', 'Unnamed')
                    ents = []
                    for e in p.get('entries', []):
                        lab = e.get('lab', [0, 0, 0])
                        ents.append({
                            'name': e.get('name', 'Color'),
                            'lab': (float(lab[0]), float(lab[1]), float(lab[2])),
                        })
                    self.palettes[name] = {'entries': ents}
            except Exception as e:
                # 파일이 깨졌으면 덮어쓰기 전에 따로 보관
                import shutil
                keep = PALETTES_FILE + dt.datetime.now().strftime(".손상_%Y%m%d_%H%M%S.json")
                try:
                    shutil.copy2(PALETTES_FILE, keep)
                except Exception:
                    keep = "(보관 실패)"
                self.palettes = {}
                self._pal_load_error = f"팔레트 파일을 읽지 못했습니다: {e}\n원래 파일은 {keep} 로 보관했습니다."
        try:
            self._hist_last = getattr(self, '_hist_last', {}); self._hist_last['pal'] = self._hist_map('pal')
        except Exception:
            pass

    def _save_palettes(self):
        try:
            data = {'palettes': [
                {
                    'name': n,
                    'entries': [
                        {'name': e['name'], 'lab': list(e['lab'])}
                        for e in p['entries']
                    ],
                }
                for n, p in self.palettes.items()
            ]}
            tmp = PALETTES_FILE + ".tmp"
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            if os.path.exists(PALETTES_FILE):
                try:
                    os.replace(PALETTES_FILE, PALETTES_FILE + ".bak")
                except Exception:
                    pass
            os.replace(tmp, PALETTES_FILE)
            self._hist_note('pal')
            self._cloud_kick()
        except Exception as e:
            messagebox.showerror("내 팔레트", f"팔레트를 저장하지 못했습니다:\n{e}")

    def _palette_names_for_compare(self):
        return ([PSEUDO_CMYK] + list(self.palettes.keys())
                + [PANTONE_PREFIX + d['ko'] for d in pantone_decks()])

    def _palette_by_name(self, name):
        if name and name.startswith(PANTONE_PREFIX):
            ko = name[len(PANTONE_PREFIX):]
            for d in pantone_decks():
                if d['ko'] == ko:
                    return {'entries': [{'name': c[0], 'lab': (c[1], c[2], c[3])} for c in d['colors']]}
            return None
        return self.palettes.get(name)

    # ----------------------------------------------------------------- Меню

    # ---- Ver 0.11: 큰 글씨 메뉴 줄(파일·기계·도구·도움말). 고른 메뉴는 파란 바탕 ----
    MENU_FONT = ('맑은 고딕', 12, 'bold')
    ITEM_FONT = ('맑은 고딕', 12)

    # Ver 0.80 (지침 50): 고친 이력 — 이색 관리·내 팔레트를 넣고·고치고·지울 때마다 누가·언제(초까지)·전→후.
    #  공용 저장소 rm200/hist 에 모바일 폰 앱과 함께 남김. [◀ 뒤로 되돌리기]·[앞으로 되돌리기 ▶], [↶ 이 고침 전으로 되돌리기], 알림에 연월일 시분초 (Ver 0.83).
    HIST_NAMES = {'records': '시료', 'master': '원본 색', 'ok': '합격 기준', 'warn': '불합격 시작', 'ref': '원본 시료',
                  'lot': '이름', 'lab': 'Lab 값', 'date': '날짜', 'no': '번호', 'memo': '메모', 'dE': 'ΔE'}

    @property
    def _hist(self):
        h = getattr(self, '_hist_obj', None)
        if h is None:
            import hist_py
            base = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
            os.makedirs(os.path.join(base, 'RM200Color'), exist_ok=True)
            remote = None
            if getattr(self, '_cloud_on', False):
                remote = (lambda: cloud.get_doc('hist'), lambda d, u: cloud.put_doc('hist', d, u, cloud.pc_name()))
            h = self._hist_obj = hist_py.HistLog(os.path.join(base, 'RM200Color', 'hist.json'),
                                                 who=lambda: 'PC ' + cloud.pc_name(), remote=remote, dev='PC')
        return h

    def _hist_map(self, kind):
        if kind == 'cm':
            cm = getattr(self, 'cm', None)
            return cloud.cm_to_map(cm) if cm is not None else None
        return cloud.pal_to_map(getattr(self, 'palettes', {}) or {})

    def _hist_note(self, kind):
        """저장한 뒤: 바로 전 모습과 견줘 바뀐 것만 이력에. 다른 기기에서 받아 온 것은 기준만 옮김."""
        try:
            now = self._hist_map(kind)
            if now is None:
                return
            last = getattr(self, '_hist_last', {})
            self._hist_last = last
            if kind not in last or getattr(self, '_cloud_applying', False):
                last[kind] = now
                return
            what, extra = getattr(self, '_hist_pending', ('', None)) or ('', None)
            self._hist_pending = None
            e = self._hist.record(kind, last[kind], now, what, depth=3 if kind == 'cm' else 2, extra=extra,
                                  ignore=('dE', 'dL', 'da', 'db'))
            last[kind] = now
            if e and not what:
                ln = __import__('hist_py').detail_lines(e, self.HIST_NAMES)
                e['w'] = ('이색 관리 ' if kind == 'cm' else '내 팔레트 ') + (ln[0] if len(ln) == 1 else '%d곳 고침' % len(ln))
                self._hist._save_local()
        except Exception:
            pass

    def _hist_base(self):
        try:
            self._hist_last = {k: self._hist_map(k) for k in ('cm', 'pal') if self._hist_map(k) is not None}
        except Exception:
            pass

    def _hist_apply(self, entries, label, more=None):
        """entries 를 거꾸로 되돌려 저장(그 자체도 이력에 '되돌림'으로 남음)."""
        import hist_py
        by = {}
        for e in entries:
            by.setdefault(e.get('k', 'cm'), []).append(e)
        if not hasattr(self, '_hist_last'):
            self._hist_base()
        for kind, L in by.items():
            m = self._hist_map(kind)
            if m is None:
                continue
            m = hist_py.HistLog.apply_reverse(m, L)
            ex = {'u': [e['id'] for e in L]}
            ex.update(more or {})
            self._hist_pending = (label, ex)
            if kind == 'cm':
                self.cm = cloud.map_to_cm(m)
                self._cm_norm()
                self._cm_save()
                try:
                    self._cm_refresh()
                except Exception:
                    pass
            else:
                cur = self._current_palette_name() if hasattr(self, '_current_palette_name') else None
                self.palettes = cloud.map_to_pal(m)
                self._save_palettes()
                try:
                    self._refresh_palette_list()
                    if cur in self.palettes:
                        self.palettes_tab_selector_var.set(cur)
                    self._refresh_palette_entries()
                except Exception:
                    pass
            self._hist_pending = None
        try:
            self._set_status(label)
        except Exception:
            pass

    def _hist_undo_last(self):
        if not hasattr(self, '_hist_last'):
            self._hist_base()
        threading.Thread(target=lambda: (self._hist.pull(), self.after(0, self._hist_undo_last2)), daemon=True).start()

    def _hist_undo_last2(self):
        # Ver 0.83 (지침 51·52·53): [◀ 뒤로 되돌리기] — 누르기 전에 무엇을·언제(연월일 시분초) 고친 것인지 보여 줌
        import hist_py
        e = self._hist.back_next()
        if not e:
            messagebox.showinfo("◀ 뒤로 되돌리기", "뒤로 되돌릴 고침이 없습니다.", parent=self)
            return
        if not messagebox.askyesno("◀ 뒤로 되돌리기", "뒤로 되돌릴까요? 아래 고침이 되돌아갑니다.\n\n고친 시각 %s · %s\n「%s」\n\n되돌린 것도 이력에 남고 [앞으로 되돌리기 ▶]로 다시 살릴 수 있습니다."
                                   % (hist_py.when(e['t']), e.get('who', ''), e.get('w', '')), parent=self):
            return
        self._hist_apply([e], '◀ 뒤로 되돌림: %s (그 기록을 고친 시각 %s)' % (e.get('w', ''), hist_py.when(e['t'])))
        messagebox.showinfo("◀ 뒤로 되돌리기", "◀ 뒤로 되돌렸습니다: %s\n그 기록을 고친 시각 %s" % (e.get('w', ''), hist_py.when(e['t'])), parent=self)

    def _hist_redo_last(self):
        if not hasattr(self, '_hist_last'):
            self._hist_base()
        threading.Thread(target=lambda: (self._hist.pull(), self.after(0, self._hist_redo_last2)), daemon=True).start()

    def _hist_redo_last2(self):
        # Ver 0.83: [앞으로 되돌리기 ▶] — 뒤로 되돌린 것을 다시 살림, 처음 고친 시각·뒤로 되돌린 시각 초까지
        import hist_py
        f = self._hist.fwd_next()
        if not f:
            messagebox.showinfo("앞으로 되돌리기 ▶", "앞으로 되돌릴 것이 없습니다.", parent=self)
            return
        o = self._hist.orig_of(f)
        w = hist_py.orig_w(f.get('w', ''))
        t0 = hist_py.when(o['t']) if o else '모름'
        if not messagebox.askyesno("앞으로 되돌리기 ▶", "앞으로 되돌릴까요? 아래 것이 다시 살아납니다.\n\n「%s」\n처음 고친 시각 %s\n뒤로 되돌린 시각 %s" % (w, t0, hist_py.when(f['t'])), parent=self):
            return
        self._hist_apply([f], '▶ 앞으로 되돌림: %s (처음 고친 시각 %s, 뒤로 되돌린 시각 %s)' % (w, t0, hist_py.when(f['t'])), {'fw': 1})
        messagebox.showinfo("앞으로 되돌리기 ▶", "앞으로 되돌렸습니다 ▶ %s\n처음 고친 시각 %s · 뒤로 되돌린 시각 %s" % (w, t0, hist_py.when(f['t'])), parent=self)

    def _hist_open(self):
        import hist_py
        if not hasattr(self, '_hist_last'):
            self._hist_base()
        hist_py.open_window(self, self._hist, 'RM200 측색계 고친 이력 (이색 관리·내 팔레트, 모바일 폰 앱 포함)',
                            lambda L, label: self._hist_apply(L, label), names=self.HIST_NAMES)

    # Ver 0.77 (지침 43·44): 관리자 비밀번호 두 번(또는 Windows Hello) — ⚠ 메뉴·지우기 기능 앞에서 묻기
    @property
    def _adm(self):
        a = getattr(self, '_adm_obj', None)
        if a is None:
            from admlock_tk import AdmLock
            base = os.environ.get('LOCALAPPDATA') or os.path.expanduser('~')
            a = self._adm_obj = AdmLock('RM200 측색계', os.path.join(base, 'RM200Color', 'admin.json'))
        return a

    def _admw(self, what, fn):
        def run(*a, **k):
            if self._adm.need(self, what):
                return fn(*a, **k)
        return run

    def _build_menu(self):
        self._menus = [
            ("파일", [("출장에서 잰 색 한꺼번에 불러오기...", lambda: self._bulk_import()),
                      ("⚠ 측정 기록 파일(MeasDataV05.dat) 저장...", self._admw("측정 기록 파일 저장", self._menu_save_dump)), None,
                      ("팔레트 모두 내보내기(JSON)...", self._on_palette_export_all),
                      ("⚠ 팔레트 가져오기(JSON)...", self._admw("팔레트 가져오기", self._on_palette_import_all)), None,
                      ("바탕화면·시작 메뉴 바로가기 (설치 선택)", lambda: self._install_dialog()), None,
                      ("끝내기", self._on_close)]),
            ("기계", [("연결", self._connect_async), ("다시 연결", self._menu_reconnect),
                      ("⚠ 기계 다시 켜기(재부팅)", self._admw("기계 다시 켜기", self._menu_reboot)),
                      ("⚠ USB 다시 연결 (뽑았다 꽂은 것처럼)", self._admw("USB 다시 연결", lambda: self._usb_reset())),
                      ("⚠ USB 드라이버 바꾸기 (새 PC에서 한 번)", self._admw("USB 드라이버 바꾸기", lambda: self._driver_offer(force=True))),
                      ("⚠ 잘못 바뀐 USB 장치 되돌리기 (마우스·블루투스 등)", self._admw("USB 장치 되돌리기", lambda: self._wrong_check(quiet=False))), None,
                      ("기계 정보", lambda: self._tab_go('기계 정보'))]),
            ("고친 이력", [("◀ 뒤로 되돌리기 (바로 전에 고친 것 하나)", lambda: self._hist_undo_last()),
                          ("앞으로 되돌리기 ▶ (뒤로 되돌린 것 다시 살리기)", lambda: self._hist_redo_last()),
                          ("📜 고친 이력 보기·되돌리기 (누가·언제·전→후)", lambda: self._hist_open())]),
            ("도구", [("기계 화면 사진 저장...", self._menu_screenshot),
                      ("온도 읽기", self._menu_temperature),
                      ("실시간 화면", lambda: self._tab_go('실시간 화면')),
                      ("⚠ 기계 원격 단추 (PC에서 기계 단추 누르기)", self._admw("기계 원격 단추", lambda: self._open_remote())), None,
                      ("팬톤 색 보기", lambda: self._tab_go('팬톤 색 보기')),
                      ("⚠ 인터넷 표준 시각과 동기화", self._admw("기계 시각 맞추기", self._on_sync_time)),
                      ("새 판 확인 (깃허브)", lambda: self._upd_check(manual=True)),
                      ("이름 바꾸기 되돌리기", lambda: self._rename_undo()),
                      ("엑스라이트 서버 업데이트 확인", lambda: self._xs_check(manual=True)), None,
                      ("🔐 관리자 비밀번호 (두 번 넣기·틀린 횟수·잠금 시간·지문)", lambda: self._adm.open_settings(self))]),
            ("도움말", [(f"사용설명서 (Ver {APP_VERSION})", self._menu_manual),
                        ("프로그램 정보", self._menu_about)]),
        ]
        self._menubar = tk.Frame(self, bg='#e9edf3')
        self._menubar.pack(fill=tk.X, side=tk.TOP)
        self._menu_lbls = []
        for title, items in self._menus:
            lb = tk.Label(self._menubar, text=title, font=self.MENU_FONT, bg='#e9edf3', fg='#222',
                          padx=18, pady=6, cursor='hand2')
            lb.pack(side=tk.LEFT)
            lb.bind('<Button-1>', lambda e, t=title: self._menu_open(t))
            lb.bind('<Enter>', lambda e, t=title: self._menu_hover(t))
            lb.bind('<Leave>', lambda e: self._menu_paint())
            self._menu_lbls.append((title, lb))
        # Ver 0.67: 맨 위 오른쪽 [⟳ 업데이트] = 지금 바로 새 판 확인 → 있으면 ① 받기 N% → ② 설치 N% → 다시 열기, 없으면 "최신판입니다"
        self._upd_btn = tk.Button(self._menubar, text="⟳ 업데이트", font=self.MENU_FONT, bg='#ffd54a', fg='#17211c',
                                  activebackground='#ffca28', relief=tk.FLAT, padx=14, pady=2, cursor='hand2',
                                  command=self._upd_now)
        self._upd_btn.pack(side=tk.RIGHT, padx=6, pady=3)
        # Ver 0.88: 새 판이 있으면 [⟳ 업데이트] 단추가 빨강·노랑으로 깜빡이고 글자에 새 판 번호가 붙음
        self._ub = UpdBlink(self, self._upd_btn, base_text="⟳ 업데이트", bg='#ffd54a', fg='#17211c')
        # Ver 0.75 (지침 37): [⟳ 업데이트] 바로 왼쪽 [📌 바탕화면 바로가기] → 설치하시겠습니까? → 체크로 고르기
        self._sc_btn = tk.Button(self._menubar, text="📌 바탕화면 바로가기", font=self.MENU_FONT, bg='#2e7d32', fg='white',
                                 activebackground='#1b5e20', activeforeground='white', relief=tk.FLAT, padx=12, pady=2,
                                 cursor='hand2', command=self._sc_top)
        self._sc_btn.pack(side=tk.RIGHT, padx=(6, 0), pady=3)
        self._menu_win = None
        self._menu_cur = None
        self.bind_all('<Escape>', lambda e: self._menu_close(), add='+')
        bp_keys(self)  # Ver 0.96 단추 자리 통일: Esc = 맨 위 창 닫기, Ctrl+S = 그 창 [💾 저장]

    def _menu_paint(self, hover=None):
        for t, lb in self._menu_lbls:
            if t == self._menu_cur:
                lb.config(bg='#1e6fd9', fg='#ffffff')
            elif t == hover:
                lb.config(bg='#cfe0f8', fg='#222')
            else:
                lb.config(bg='#e9edf3', fg='#222')

    def _menu_hover(self, title):
        if self._menu_win is not None and self._menu_cur != title:
            self._menu_open(title)
        else:
            self._menu_paint(hover=title)

    def _menu_close(self):
        if self._menu_win is not None:
            try:
                self._menu_win.destroy()
            except Exception:
                pass
        self._menu_win = None
        self._menu_cur = None
        self._menu_paint()

    def _menu_open(self, title):
        was = self._menu_cur
        self._menu_close()
        if was == title:
            return
        items = dict(self._menus)[title]
        lb = dict(self._menu_lbls)[title]
        w = tk.Toplevel(self)
        w.overrideredirect(True)
        w.configure(bg='#9aa6b8')
        inner = tk.Frame(w, bg='#ffffff')
        inner.pack(padx=1, pady=1)
        for it in items:
            if it is None:
                tk.Frame(inner, height=1, bg='#d5dbe5').pack(fill=tk.X, padx=6, pady=3)
                continue
            text, cmd = it
            row = tk.Label(inner, text=text, font=self.ITEM_FONT, bg='#ffffff', fg='#222',
                           anchor='w', padx=18, pady=7, cursor='hand2')
            row.pack(fill=tk.X)
            row.bind('<Enter>', lambda e, r=row: r.config(bg='#1e6fd9', fg='#ffffff'))
            row.bind('<Leave>', lambda e, r=row: r.config(bg='#ffffff', fg='#222'))
            row.bind('<Button-1>', lambda e, c=cmd: (self._menu_close(), self.after(10, c)))
        w.update_idletasks()
        w.geometry(f"+{lb.winfo_rootx()}+{lb.winfo_rooty() + lb.winfo_height()}")
        w.lift()
        self._menu_win = w
        self._menu_cur = title
        self._menu_paint()
        # 메뉴 바깥을 누르면 닫기
        self.bind('<Button-1>', self._menu_click_out, add='+')

    def _menu_click_out(self, e):
        if self._menu_win is None:
            return
        wdg = e.widget
        try:
            if str(wdg).startswith(str(self._menu_win)) or wdg in dict(self._menu_lbls).values():
                return
        except Exception:
            pass
        self._menu_close()

    def _menu_manual(self):
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        cand = [os.path.join(root, f"사용설명서_Ver {APP_VERSION}.txt"), os.path.join(root, f"사용설명서_Ver{APP_VERSION}.txt")]
        try:
            cand += sorted(os.path.join(root, f) for f in os.listdir(root)
                           if f.startswith("사용설명서") and f.endswith(".txt"))
        except Exception:
            pass
        text = None
        for c in cand:
            try:
                with open(c, encoding='utf-8-sig') as f:
                    text = f.read()
                break
            except Exception:
                continue
        if text is None:
            messagebox.showerror("사용설명서", "프로그램 폴더에서 사용설명서 파일을 찾지 못했습니다.")
            return
        w = tk.Toplevel(self)
        w.title(f"RM200 측색계 사용설명서  Ver {APP_VERSION}")
        w.geometry("900x700")
        fr = ttk.Frame(w); fr.pack(fill=tk.BOTH, expand=True)
        t = tk.Text(fr, wrap='word', font=('맑은 고딕', 11), padx=14, pady=10, spacing1=2, spacing3=2)
        sb = ttk.Scrollbar(fr, command=t.yview); t.configure(yscrollcommand=sb.set)
        sb.pack(side=tk.RIGHT, fill=tk.Y); t.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        t.insert('1.0', text)
        t.configure(state=tk.DISABLED)
        self._manual_win = w

    # ------------------------------------------------------------------ UI

    def _build_ui(self):
        self._build_status_bar()
        self._build_cloud_bar()
        self._build_top_bar()
        # Ver 0.22: 새로 뜨는 창(경고, 원격 단추, 찾기 등)은 늘 프로그램 창이 있는 모니터 한가운데에
        self.bind_class('Toplevel', '<Map>', self._center_new_window, add='+')
        for k, code in (('Up', 2), ('Down', 3), ('Left', 4), ('Right', 5), ('Return', 1), ('KP_Enter', 1)):
            self.bind_all(f'<KeyPress-{k}>', lambda e, c=code: self._remote_key_event(e, c), add='+')

        # 0.6: 탭 대신 큰 단추 줄(열린 탭은 파란 바탕). 윈도우 화면 방식과 상관없이 늘 같은 모양.
        st = ttk.Style(self)
        st.layout('Plain.TNotebook.Tab', [])
        self._tabbar = tk.Frame(self, bg='#dfe4ec')
        self._tabbar.pack(fill=tk.X, padx=6, pady=(6, 0))
        self._notebook = ttk.Notebook(self, style='Plain.TNotebook')
        self._notebook.pack(fill=tk.BOTH, expand=True, padx=6, pady=(0, 0))

        self._tab_measurement(self._notebook)   # 0
        self._tab_palettes(self._notebook)      # 1
        self._tab_device(self._notebook)        # 2
        self._tab_files(self._notebook)         # 3
        self._tab_fandecks(self._notebook)      # 4
        self._tab_calibration(self._notebook)   # 5
        self._tab_screen_keys(self._notebook)   # 6
        self._tab_preview(self._notebook)       # 7
        self._tab_pantone(self._notebook)       # 2 로 끼워 넣음
        self._tab_cm(self._notebook)            # Ver 0.21: "이색 관리"
        self._tab_photo(self._notebook)         # Ver 0.58: "사진으로 찾기"
        # Ver 0.58: 이 프로그램의 주된 일 = 이색 관리 → 맨 앞, 컬러 찾기·비교, 사진으로 찾기 차례
        self._notebook.insert(0, self._cm_frame)
        self._notebook.insert(2, self._ph_frame)
        self._build_tab_buttons()
        self._notebook.select(0)

    # ---- 0.4: 윗줄(버전, 연결 불빛, 기계 시각, 표준 시각 맞추기) ----
    def _build_top_bar(self):
        bar = tk.Frame(self, bg='#f4f6fa', bd=0, highlightthickness=1, highlightbackground='#d5dbe5')
        bar.pack(fill=tk.X, side=tk.TOP, padx=6, pady=(6, 0))
        tk.Label(bar, text=f"RM200 측색계  Ver {APP_VERSION}", bg="#f4f6fa", fg="#1e3a5f",
                 font=('맑은 고딕', 11, 'bold')).pack(side=tk.LEFT, padx=(8, 14), pady=6)
        self._led = tk.Canvas(bar, width=22, height=22, bg='#f4f6fa', highlightthickness=0)
        self._led.pack(side=tk.LEFT, pady=6)
        self._led_dot = self._led.create_oval(3, 3, 19, 19, fill='#c62828', outline='')
        self._led_text = tk.Label(bar, text="기계 연결 안 됨", bg='#f4f6fa', fg='#c62828',
                                  font=('맑은 고딕', 10, 'bold'), width=28, anchor='w')
        self._led_text.pack(side=tk.LEFT, padx=(6, 8))
        self._alert_btn = tk.Button(bar, text="경고 보기", command=lambda: self._show_alert_window(
            getattr(self, '_last_lcd', None)), relief=tk.FLAT, padx=10, pady=2,
            font=('맑은 고딕', 10, 'bold'), bg='#c62828', fg='white', activebackground='#9e1f1f',
            activeforeground='white', cursor='hand2')
        self._usb_btn = tk.Button(bar, text="USB 다시 연결", command=lambda: self._usb_reset(),
            relief=tk.FLAT, padx=10, pady=2, font=('맑은 고딕', 10, 'bold'), bg='#ef6c00', fg='white',
            activebackground='#c25700', activeforeground='white', cursor='hand2')
        self._devtime_var = tk.StringVar(value="기계 시각: -")
        self._devtime_lbl = tk.Label(bar, textvariable=self._devtime_var, bg='#f4f6fa', fg='#333',
                                     font=('맑은 고딕', 10, 'bold'), width=48, anchor='e')
        self._devtime_lbl.pack(side=tk.LEFT)   # Ver 0.27: 글자를 오른쪽에 붙여 [맞음] 단추와 딱 붙게
        # Ver 0.10: 동기화 단추는 기계 시각 바로 옆, 맞으면 꺼짐("맞음"), 틀리면 켜짐
        self._sync_btn = tk.Button(bar, text="확인 중", command=self._on_sync_time,
                                   relief=tk.FLAT, padx=12, pady=2, font=('맑은 고딕', 10, 'bold'),
                                   cursor='hand2', state=tk.DISABLED, bg='#d5dbe5', fg='#666',
                                   disabledforeground='#666')
        self._sync_btn.pack(side=tk.LEFT, padx=(2, 0), pady=4)
        self._cal_lbl = tk.Label(bar, text="", bg='#f4f6fa', fg='#555', font=('맑은 고딕', 11, 'bold'))
        self._cal_lbl.pack(side=tk.LEFT, padx=(20, 0))
        self._cal_btn = tk.Button(bar, text="교정하기", command=self._auto_calibrate,
                                  relief=tk.FLAT, padx=12, pady=3, font=('맑은 고딕', 11, 'bold'),
                                  bg='#e65100', fg='white', activebackground='#bf4300',
                                  activeforeground='white', cursor='hand2')
        self._cal_first = None
        # 엑스라이트 서버 상태(오른쪽)
        self._xs_btn = tk.Button(bar, text="팬덱 새 판 확인", command=self._on_xs_button,
                                 relief=tk.FLAT, padx=12, pady=2, font=('맑은 고딕', 10, 'bold'),
                                 cursor='hand2', bg='#1e6fd9', fg='white', activebackground='#1559b0',
                                 activeforeground='white', disabledforeground='#666')
        self._xs_btn.pack(side=tk.RIGHT, padx=8, pady=4)
        self._xs_text = tk.Label(bar, text="팬덱 확인 전", bg='#f4f6fa', fg='#555',
                                 font=('맑은 고딕', 10))
        self._xs_text.pack(side=tk.RIGHT, padx=(16, 0))
        self._xs_led = tk.Canvas(bar, width=18, height=18, bg='#f4f6fa', highlightthickness=0)
        self._xs_led.pack(side=tk.RIGHT, padx=(0, 4))
        self._xs_dot = self._xs_led.create_oval(2, 2, 16, 16, fill='#b0b6c0', outline='')
        self._xs_state = 'idle'     # idle / talk / ok / new / err
        self._xs_new = []
        self._xs_checked = False
        self._led_phase = 0
        self._led_state = 'off'     # off / ok / talk / lost
        self._hb_fail = 0
        self._hb_n = 0
        self._time_offset = None    # 기계 시각 - PC 시각(초)
        self._time_asked = False
        self._last_ok = time.time()
        self._dev_ref = None        # (기계 시각, 읽은 순간 PC 시각)
        self.after(250, self._led_tick)
        self.after(1000, self._clock_tick)
        self.after(2000, self._heartbeat)

    # Ver 0.12: 기계 시각은 1초마다 같은 자리에서 흘러가게(읽은 값 + 흐른 시간). 주고받는 중에도 그대로.
    def _clock_tick(self):
        try:
            self._paint_devtime()
        except Exception:
            pass
        self.after(1000, self._clock_tick)

    def _paint_devtime(self):
        ref = self._dev_ref
        if ref is None:
            if not self.connected:
                self._devtime_var.set("기계 시각: 연결되면 읽습니다")
            else:
                self._devtime_var.set("기계 시각: 읽는 중" + (" (측정이 끝나면)" if self.busy else ""))
            self._devtime_lbl.config(fg='#888')
            return
        t = ref[0] + (dt.datetime.now() - ref[1])
        txt = "기계 시각: " + t.strftime("%Y-%m-%d %H:%M:%S")
        if not self.connected:
            self._devtime_var.set(txt + "  (마지막으로 읽은 값)")
            self._devtime_lbl.config(fg='#888')
            return
        off = self._time_offset or 0
        if abs(off) >= 120:
            self._devtime_var.set(txt + f"  (PC보다 {self._fmt_gap(off)})")
            self._devtime_lbl.config(fg='#c62828')
        else:
            self._devtime_var.set(txt)
            self._devtime_lbl.config(fg='#2e7d32')

    def _led_tick(self):
        self._led_phase ^= 1
        ph = self._led_phase
        st = self._led_state
        talking = (time.time() - getattr(rm, 'LAST_IO', 0)) < 0.8
        if st == 'gone':
            dot, text, fg = ('#c62828', '#c62828'), "USB가 빠졌습니다 · 꽂으면 저절로 연결", '#c62828'
        elif st == 'lost':
            dot, text, fg = ('#c62828', '#f4b0b0'), "기계가 대답하지 않습니다", '#c62828'
        elif st == 'connecting':
            dot, text, fg = ('#ef6c00', '#ffd2a6'), "기계에 다시 연결하는 중", '#ef6c00'
        elif not self.connected:
            dot, text, fg = ('#c62828', '#c62828'), "기계 연결 안 됨", '#c62828'
        elif getattr(self, '_dev_alert', False) and not self.busy:
            dot, text, fg = ('#c62828', '#ffd2a6'), "기계 화면에 경고가 떠 있습니다", '#c62828'
        elif talking:
            dot, text, fg = ('#39ff14', '#c8ffb8'), "기계와 주고받는 중", '#1a9e00'
        else:
            ago = time.time() - getattr(self, '_last_ok', time.time())
            dot, text, fg = ('#2e7d32', '#2e7d32'), "기계 연결됨", '#2e7d32'
            if ago > 6:
                text = f"기계 연결됨 (마지막 대답 {int(ago)}초 전)"
        try:
            want = (st in ('lost', 'off') or (not self.connected and st != 'gone')) \
                and not getattr(self, '_usb_resetting', False)
            if want and not self._usb_btn.winfo_ismapped():
                self._usb_btn.pack(side=tk.LEFT, padx=(0, 10), pady=4, after=self._led_text)
            elif not want and self._usb_btn.winfo_ismapped():
                self._usb_btn.pack_forget()
        except Exception:
            pass
        if getattr(self, '_usb_resetting', False):
            dot, text, fg = ('#ef6c00', '#ffd2a6'), "USB를 다시 연결하는 중", '#ef6c00'
        try:
            self._led.itemconfig(self._led_dot, fill=dot[ph])
            self._led_text.config(text=text, fg=fg)
            xst = 'talk' if xs.ACTIVE or self._xs_state == 'talk' else self._xs_state
            xcol = {'idle': ('#b0b6c0', '#b0b6c0'), 'talk': ('#39ff14', '#c8ffb8'),
                    'ok': ('#2e7d32', '#2e7d32'), 'new': ('#ef6c00', '#ffd2a6'),
                    'err': ('#c62828', '#c62828')}[xst]
            self._xs_led.itemconfig(self._xs_dot, fill=xcol[ph])
        except Exception:
            return
        self.after(250, self._led_tick)

    def _heartbeat(self):
        """2초마다: USB 꽂힘 확인 → 연결돼 있으면 짧게 물어봄, 빠졌다 꽂히면 저절로 연결."""
        try:
            self._hb_tick()
        finally:
            self.after(3000, self._heartbeat)   # Ver 0.37: 2초 → 3초(USB를 덜 건드림)

    def _hb_tick(self):
        if getattr(self, '_hb_running', False):
            return
        self._hb_running = True
        busy = self.busy or getattr(self, 'preview_running', False)
        connected = self.connected
        self._hb_n += 1
        want_time = (self._hb_n % 8 == 1)
        want_scr = (self._hb_n % 5 == 3) or getattr(self, '_dev_alert', False)

        def worker():
            res = {'present': None, 'ok': None, 't': None, 'reconnected': False, 'err': None}
            try:
                res['present'] = rm.Present()
                if not res['present']:
                    pass
                elif connected and not busy:
                    try:
                        res['ok'] = rm.Ping()
                        if res['ok'] and want_scr:
                            try:
                                with rm.LOCK:
                                    res['lcd'] = rm.GetLcdData()
                                res['alert'] = lcd_has_alert(res['lcd'])
                            except Exception:
                                res['alert'] = None
                        if res['ok'] and want_time:
                            with rm.LOCK:
                                res['t'] = rm.GetTimeDT()
                                try:
                                    res['cal'] = (rm.GetCalibrationState(), rm.GetTimeToCalibExpired())
                                except Exception:
                                    res['cal'] = None
                    except Exception as e:
                        res['ok'] = False
                        res['err'] = e
                elif not connected and not busy and getattr(self, '_auto_connect', True) \
                        and time.time() >= getattr(self, '_ac_next', 0):
                    # Ver 0.37: 붙이기 실패가 이어지면 3·6·12·24·48·60초로 간격을 늘림
                    # (전에는 2초마다 USB 설정을 다시 걸어 USB가 먹통 되기 쉬웠음)
                    self.after(0, lambda: setattr(self, '_led_state', 'connecting'))
                    try:
                        rm.Connect()
                        res['reconnected'] = True
                        self._ac_gap = 0
                    except Exception as e:
                        res['err'] = e
                        self._ac_gap = min(60, max(3, getattr(self, '_ac_gap', 0) * 2 or 3))
                        self._ac_next = time.time() + self._ac_gap
                        self._meas_log(f"[USB] 붙이기 실패, {self._ac_gap}초 뒤 다시: {e}")
            finally:
                self.after(0, lambda: self._on_hb(res, busy))
        threading.Thread(target=worker, daemon=True).start()

    def _on_hb(self, res, busy):
        self._hb_running = False
        if busy:
            # 측정·기계 다시 켜기 중: 기계가 잠깐 빠졌다 들어오는 건 정상. 표시만 하고 손대지 않음.
            self._led_state = 'connecting' if res['present'] is False else ('ok' if self.connected else self._led_state)
            return
        if res['present'] is False:
            self._ac_gap = 0; self._ac_next = 0     # 다시 꽂으면 바로 붙임
            if self.connected or self._led_state != 'gone':
                try:
                    rm.Disconnect()
                except Exception:
                    pass
            self.connected = False
            self._led_state = 'gone'
            self._paint_devtime()
            self._sync_btn.config(state=tk.DISABLED, text="연결 안 됨", bg='#d5dbe5', disabledforeground='#888')
            return
        if res['reconnected']:
            self.connected = True
            self._hb_fail = 0
            self._last_ok = time.time()
            self._led_state = 'ok'
            self._hb_n = 0
            self._update_status_bar(extra="기계에 다시 연결했습니다")
            self._refresh_file_info_async()
            return
        if not self.connected:
            if res['err'] is not None:
                self._led_state = 'off'
                if self._is_driver_err(res['err']):
                    self._driver_offer()
                    return
                # Ver 0.37: 저절로 USB 초기화(포트 리셋)는 하지 않음 — 간격을 늘려 다시 붙이기만
            return
        if busy or res['ok'] is None:
            return
        if res['ok']:
            self._hb_fail = 0
            self._last_ok = time.time()
            self._led_state = 'ok'
            if res['t'] is not None:
                self._show_device_time(res['t'])
            if res.get('cal'):
                self._show_calib(*res['cal'])
            if res.get('alert') is not None:
                if res.get('lcd'):
                    self._last_lcd = res['lcd']
                self._set_dev_alert(res['alert'], res.get('lcd'))
            return
        self._hb_fail += 1
        if self._hb_fail >= 3:   # Ver 0.37: 3번 연속(약 9초) 대답이 없을 때만, USB 초기화 없이 닫고 다시 붙임
            # 꽂혀 있는데 대답이 없음 → 연결을 닫고 다음 차례에 다시 연결
            try:
                rm.Disconnect()
            except Exception:
                pass
            self.connected = False
            self._led_state = 'lost'

    def _set_dev_alert(self, on, lcd=None):
        was = getattr(self, '_dev_alert', False)
        self._dev_alert = bool(on)
        try:
            if on:
                self._alert_btn.pack(side=tk.LEFT, padx=(10, 0), pady=4, after=self._led_text)
            else:
                self._alert_btn.pack_forget()
        except Exception:
            pass
        if on and not was:
            self._show_alert_window(lcd)
        if not on:
            w = getattr(self, '_alert_win', None)
            if w is not None:
                try:
                    w.destroy()
                except Exception:
                    pass
                self._alert_win = None

    def _show_alert_window(self, lcd=None):
        w = getattr(self, '_alert_win', None)
        if w is not None:
            try:
                w.lift()
                return
            except Exception:
                pass
        w = tk.Toplevel(self)
        self._alert_win = w
        w.title("기계 화면에 경고가 떠 있습니다")
        w.configure(bg='#ffffff')
        w.transient(self)
        tk.Label(w, text="기계 화면에 경고(또는 오류) 창이 떠 있습니다", bg='#ffffff', fg='#c62828',
                 font=('맑은 고딕', 13, 'bold')).pack(padx=16, pady=(14, 4))
        tk.Label(w, text="경고가 떠 있는 동안 기계는 측정 명령을 받지 않습니다.\n"
                         "기계 가운데 단추를 한 번 누르거나, 아래 단추로 기계를 다시 켜면 지워집니다.\n"
                         "(다시 켜도 측정 기록·교정 자료는 그대로입니다)",
                 bg='#ffffff', fg='#333', justify=tk.LEFT, font=('맑은 고딕', 10)).pack(padx=16)
        self._alert_img = None
        try:
            if lcd:
                im = lcd_image(lcd).resize((LCD_W * 2, LCD_H * 2), Image.NEAREST)
                self._alert_img = ImageTk.PhotoImage(im)
                tk.Label(w, image=self._alert_img, bg='#ffffff', bd=1, relief=tk.SOLID).pack(pady=10)
        except Exception:
            pass
        bf = tk.Frame(w, bg='#ffffff'); bf.pack(pady=(4, 14))
        self._alert_reboot_btn = tk.Button(
            bf, text="기계 다시 켜서 경고 지우기", command=self._on_alert_reboot, relief=tk.FLAT,
            padx=14, pady=4, font=('맑은 고딕', 11, 'bold'), bg='#1e6fd9', fg='white',
            activebackground='#1559b0', activeforeground='white', cursor='hand2')
        self._alert_reboot_btn.pack(side=tk.LEFT, padx=6)
        tk.Button(bf, text="PC에서 기계 단추 누르기", command=lambda: (w.destroy(), setattr(self, '_alert_win', None),
                                                              self._open_remote()),
                  relief=tk.FLAT, padx=14, pady=4, font=('맑은 고딕', 11, 'bold'), bg='#e65100', fg='white',
                  activebackground='#bf4300', activeforeground='white', cursor='hand2').pack(side=tk.LEFT, padx=6)
        tk.Button(bf, text="USB 다시 연결", command=lambda: self._usb_reset(),
                  relief=tk.FLAT, padx=14, pady=4, font=('맑은 고딕', 11, 'bold'), bg='#ef6c00', fg='white',
                  activebackground='#c25700', activeforeground='white', cursor='hand2').pack(side=tk.LEFT, padx=6)
        tk.Button(bf, text="닫기", command=lambda: (w.destroy(), setattr(self, '_alert_win', None)),
                  relief=tk.FLAT, padx=14, pady=4, font=('맑은 고딕', 11), cursor='hand2').pack(side=tk.LEFT, padx=6)
        w.protocol("WM_DELETE_WINDOW", lambda: (w.destroy(), setattr(self, '_alert_win', None)))

    def _center_new_window(self, e):
        w = e.widget
        try:
            if not isinstance(w, tk.Toplevel) or getattr(w, '_rm_centered', False):
                return
            if w.overrideredirect():      # 메뉴처럼 스스로 자리 잡는 창은 그대로
                return
            w._rm_centered = True
            self.center_on_app(w)
        except Exception:
            pass

    def center_on_app(self, w):
        """창 w 를 프로그램 창 한가운데로(다른 모니터에 있어도 그 모니터로)."""
        w.update_idletasks()
        ww = max(w.winfo_width(), w.winfo_reqwidth())
        wh = max(w.winfo_height(), w.winfo_reqheight())
        ax, ay = self.winfo_rootx(), self.winfo_rooty()
        aw, ah = self.winfo_width(), self.winfo_height()
        x = ax + (aw - ww) // 2
        y = ay + max(0, (ah - wh) // 2)
        w.geometry(f"+{x}+{y}")
        try:
            w.lift(); w.focus_force()
        except Exception:
            pass

    # ==================================================================
    #  Ver 0.26: 공용 저장소 · 깃허브 새 판 · 드라이버 안내 · 설치 선택 · 주소 나눠 주기 · 5초 누르기
    # ==================================================================
    def _build_cloud_bar(self):
        bar = tk.Frame(self, bg='#eef2f7', highlightthickness=1, highlightbackground='#d5dbe5')
        bar.pack(fill=tk.X, side=tk.BOTTOM, padx=6, pady=(2, 2))
        self._cloud_dot = tk.Label(bar, text="●", bg='#eef2f7', fg='#b0b6c0', font=('맑은 고딕', 11))
        self._cloud_dot.pack(side=tk.LEFT, padx=(8, 2))
        self._cloud_lbl = tk.Label(bar, text="공용 저장소: 확인 중", bg='#eef2f7', fg='#555',
                                   font=('맑은 고딕', 9, 'bold'))
        self._cloud_lbl.pack(side=tk.LEFT)
        tk.Label(bar, text="   켜진 PC:", bg='#eef2f7', fg='#555', font=('맑은 고딕', 9)).pack(side=tk.LEFT)
        self._online_fr = tk.Frame(bar, bg='#eef2f7'); self._online_fr.pack(side=tk.LEFT, padx=(4, 0))
        self._online_phase = 0
        sh = tk.Frame(bar, bg='#eef2f7'); sh.pack(side=tk.RIGHT, padx=6, pady=3)
        tk.Label(sh, text="주소 나눠 주기:", bg='#eef2f7', fg='#1e3a5f',
                 font=('맑은 고딕', 9, 'bold')).pack(side=tk.LEFT, padx=(0, 4))

        def sb(txt, cmd, bg):
            tk.Button(sh, text=txt, command=cmd, relief=tk.FLAT, bg=bg, fg='white', cursor='hand2',
                      activebackground=bg, activeforeground='white',
                      font=('맑은 고딕', 9, 'bold'), padx=8, pady=1).pack(side=tk.LEFT, padx=2)
        sb("주소 복사", lambda: self._share('copy'), '#455a64')
        sb("카카오톡", lambda: self._share('kakao'), '#c9a800')
        sb("플로우", lambda: self._share('flow'), '#5b4bd5')
        sb("메일", lambda: self._share('mail'), '#1e6fd9')
        sb("다른 앱", lambda: self._share('other'), '#607d8b')
        sb("QR 코드", lambda: self._share('qr'), '#111111')
        # Ver 0.75: 아래 줄 바로가기 단추는 오른쪽 위 [📌 바탕화면 바로가기] 하나로 합침 (지침 14·37)

    # ---- 주소 나눠 주기 ----
    def _share(self, how):
        url = upd.PAGE
        text = f"RM200 측색계 받기(어느 PC든 최신 판): {url}"
        try:
            self.clipboard_clear(); self.clipboard_append(text); self.update()
        except Exception:
            pass
        opened = False
        try:
            if how == 'kakao' and os.name == 'nt':
                os.startfile('kakaotalk://'); opened = True
            elif how == 'flow':
                import webbrowser
                webbrowser.open('https://flow.team'); opened = True
            elif how == 'mail':
                import webbrowser, urllib.parse
                webbrowser.open('mailto:?subject=' + urllib.parse.quote('RM200 측색계')
                                + '&body=' + urllib.parse.quote(text)); opened = True
            elif how == 'qr':
                # Ver 0.43: 모바일 폰 앱·PC 받기 주소 QR 두 개를 크게 보여 주는 쪽을 엶
                import webbrowser
                webbrowser.open('https://ds4eqm-lgtm.github.io/rm200-color/phone/qr.html'); opened = True
            elif how == 'other' and os.name == 'nt':
                os.startfile(url); opened = True
        except Exception:
            opened = False
        names = {'copy': '', 'kakao': '카카오톡', 'flow': '플로우', 'mail': '메일', 'other': '받는 곳 페이지', 'qr': 'QR 코드 쪽'}
        if how == 'copy' or not opened:
            self._set_status(f"주소를 복사했습니다. 보낼 곳에 붙여 넣기(Ctrl+V) 하십시오: {url}")
        else:
            self._set_status(f"주소를 복사하고 {names[how]}을(를) 열었습니다. 대화창에 붙여 넣기(Ctrl+V) 하십시오.")

    # ---- 공용 저장소 ----
    def _cloud_start(self):
        self._cloud_on = not os.environ.get('RM200_NO_CLOUD')
        sd = os.path.join(os.path.dirname(os.path.abspath(PALETTES_FILE)), '.sync')
        try:
            os.makedirs(sd, exist_ok=True)
        except Exception:
            self._cloud_on = False
        self._sync_dir = sd
        pid_path = os.path.join(sd, 'pc_id')
        try:
            self._pc_id = open(pid_path, encoding='utf-8').read().strip()
        except Exception:
            import uuid
            self._pc_id = uuid.uuid4().hex[:12]
            try:
                open(pid_path, 'w', encoding='utf-8').write(self._pc_id)
            except Exception:
                pass
        self._pc_name = cloud.pc_name()
        if not self._cloud_on:
            self._cloud_show('off', "공용 저장소 꺼짐(이 PC에만 저장)")
            return
        self._cdocs = {'palettes': cloud.Doc('palettes', sd), 'cm': cloud.Doc('cm', sd)}
        self._cloud_busy = False
        self._cloud_again = False
        self._cloud_run()
        self._cloud_loop()
        self._presence_loop()

    def _cloud_show(self, st, text):
        col = {'ok': '#2e7d32', 'talk': '#39b81e', 'off': '#b0b6c0', 'err': '#c62828'}[st]
        try:
            self._cloud_dot.config(fg=col); self._cloud_lbl.config(text=text, fg=col if st != 'off' else '#555')
        except Exception:
            pass

    def _cloud_loop(self):
        self.after(30000, self._cloud_loop)
        self._cloud_run()

    def _cloud_kick(self):
        if not getattr(self, '_cloud_on', False) or getattr(self, '_cloud_applying', False):
            return
        if getattr(self, '_cloud_kick_id', None):
            try:
                self.after_cancel(self._cloud_kick_id)
            except Exception:
                pass
        self._cloud_kick_id = self.after(800, self._cloud_run)

    def _cloud_snapshot(self):
        cm = getattr(self, 'cm', None)
        return {'palettes': cloud.pal_to_map(self.palettes),
                'cm': cloud.cm_to_map(cm) if cm is not None else None}

    def _cloud_run(self):
        self._cloud_kick_id = None
        if not getattr(self, '_cloud_on', False):
            return
        if self._cloud_busy:
            self._cloud_again = True
            return
        self._cloud_busy = True
        snap = self._cloud_snapshot()
        self._cloud_show('talk', "공용 저장소와 맞추는 중")

        def worker():
            out, err = {}, None
            try:
                for k, local in snap.items():
                    if local is None:
                        continue
                    out[k] = self._cdocs[k].sync(local, self._pc_name)
            except Exception as e:
                err = e
            self.after(0, lambda: self._cloud_done(snap, out, err))
        threading.Thread(target=worker, daemon=True).start()

    def _cloud_done(self, snap, out, err):
        self._cloud_busy = False
        now = self._cloud_snapshot()
        changed_here = (now != snap)
        if not changed_here:
            self._cloud_applying = True
            try:
                if 'palettes' in out and out['palettes'] != snap['palettes']:
                    cur = self._current_palette_name() if hasattr(self, '_current_palette_name') else None
                    self.palettes = cloud.map_to_pal(out['palettes'])
                    self._save_palettes()
                    try:
                        self._refresh_palette_list()
                        if cur in self.palettes:
                            self.palettes_tab_selector_var.set(cur)
                        self._refresh_palette_entries()
                    except Exception:
                        pass
                if 'cm' in out and snap.get('cm') is not None and out['cm'] != snap['cm']:
                    self.cm = cloud.map_to_cm(out['cm'])
                    self._cm_norm()
                    self._cm_save()
                    try:
                        self._cm_refresh()
                    except Exception:
                        pass
            finally:
                self._cloud_applying = False
        if err is not None:
            self._cloud_show('err', "공용 저장소 연결 안 됨(이 PC에 저장, 연결되면 맞춤)")
        else:
            self._cloud_show('ok', "공용 저장소: 다른 PC와 같음 " + time.strftime('%H:%M:%S'))
        if changed_here or self._cloud_again:
            self._cloud_again = False
            self._cloud_kick()

    def _presence_loop(self):
        self.after(60000, self._presence_loop)

        def worker():
            lst = None
            try:
                cloud.beat(self._pc_id, self._pc_name, APP_VERSION)
                lst = cloud.online()
            except Exception:
                lst = None
            self.after(0, lambda: self._show_online(lst))
        threading.Thread(target=worker, daemon=True).start()

    def _show_online(self, lst):
        fr = self._online_fr
        for w in fr.winfo_children():
            w.destroy()
        if lst is None:
            tk.Label(fr, text="-", bg='#eef2f7', fg='#888', font=('맑은 고딕', 9)).pack(side=tk.LEFT)
            return
        self._online_dots = []
        for pid, name, ver in lst:
            me = (pid == self._pc_id)
            chip = tk.Frame(fr, bg='#ffffff', highlightthickness=1, highlightbackground='#9ccc9c')
            chip.pack(side=tk.LEFT, padx=2)
            d = tk.Label(chip, text="●", bg='#ffffff', fg='#2e7d32', font=('맑은 고딕', 8))
            d.pack(side=tk.LEFT, padx=(4, 0))
            tk.Label(chip, text=f"{name}{' (이 PC)' if me else ''} {VL(ver)}", bg='#ffffff', fg='#1e3a5f',
                     font=('맑은 고딕', 8, 'bold')).pack(side=tk.LEFT, padx=(2, 5))
            self._online_dots.append(d)
        if not getattr(self, '_online_blinking', False):
            self._online_blinking = True
            self._online_blink()

    def _online_blink(self):
        self._online_phase ^= 1
        for d in getattr(self, '_online_dots', []):
            try:
                d.config(fg='#2e7d32' if self._online_phase else '#a5d6a7')
            except Exception:
                pass
        self.after(600, self._online_blink)

    # ---- 깃허브 새 판 ----
    def _upd_start(self):
        if os.environ.get('RM200_NO_UPDATE'):
            return
        self._upd_check()
        self.after(10 * 60 * 1000, self._upd_start)   # Ver 0.88: 10분마다 확인 → 새 판이면 단추 깜빡임

    def _upd_now(self):
        self._set_status("새 판이 있는지 깃허브에서 확인하는 중...")
        self._upd_check(manual=True)

    def _upd_check(self, manual=False):
        def worker():
            info, err = None, None
            try:
                info = upd.check(APP_VERSION)
            except Exception as e:
                err = e
            self.after(0, lambda: self._upd_found(info, err, manual))
        threading.Thread(target=worker, daemon=True).start()

    def _upd_found(self, info, err, manual):
        if err is not None:
            if manual:
                messagebox.showinfo("새 판 확인", f"깃허브에 연결하지 못했습니다.\n{err}", parent=self)
            return
        if not info:
            self._ub.off()
            if manual:
                self._set_status(f"지금 쓰는 Ver {APP_VERSION}이(가) 최신판입니다.")
                messagebox.showinfo("업데이트", f"지금 쓰는 Ver {APP_VERSION}이(가) 최신판입니다.", parent=self)
            return
        self._ub.on(info.get('ver', ''))
        if info.get('full'):
            self._ub.on(info.get('ver', ''), '새 압축을 받아야 합니다. 이 단추를 눌러 주세요.')
            self._set_status(f"새 판 Ver {info['ver']}은(는) 새 압축을 받아야 합니다: {upd.PAGE}")
            if manual or not getattr(self, '_upd_full_told', False):
                self._upd_full_told = True
                if messagebox.askyesno("새 판", f"새 판 Ver {info['ver']}은(는) 바탕 부품도 바뀌어 새로 받아야 합니다.\n"
                                       "받는 곳 페이지를 열까요? (내 팔레트·이색 장부는 공용 저장소에 있어 그대로입니다)",
                                       parent=self):
                    import webbrowser
                    webbrowser.open(upd.PAGE)
            return
        self._upd_pending = info
        self._upd_try_apply()

    def _upd_editing(self):
        """측정·교정·창이 떠 있는 동안은 기다림."""
        if self.busy or getattr(self, '_usb_resetting', False):
            return True
        for w in self.winfo_children():
            # Ver 0.85: 관리자 확인(잠금) 창은 하던 일이 아님 → 잠금 화면이 떠 있어도 저절로 업데이트
            if getattr(w, '_alk_lock', False):
                continue
            if isinstance(w, tk.Toplevel) and w.winfo_exists() and w.winfo_viewable():
                return True
        return False

    def _upd_try_apply(self):
        info = getattr(self, '_upd_pending', None)
        if not info:
            return
        if self._upd_editing():
            self._ub.on(info['ver'], '하던 일이 끝나면 저절로 바꿉니다.')
            self._set_status(f"새 판 {info['ver']}이(가) 있습니다. 하던 일이 끝나면 저절로 바꿉니다.")
            self.after(5000, self._upd_try_apply)
            return
        self._upd_pending = None
        self._set_status(f"새 판 {info['ver']}(으)로 바꾸는 중입니다...")

        def worker():
            err = None
            try:
                upd.apply(info, progress=lambda t: self.after(0, lambda t=t: self._set_status(t)))
            except Exception as e:
                err = e
            self.after(0, lambda: self._upd_applied(info, err))
        threading.Thread(target=worker, daemon=True).start()

    def _upd_applied(self, info, err):
        if err is not None:
            self._ub.on(info.get('ver', ''), '저절로 바꾸지 못했습니다. 이 단추를 누르면 다시 해 봅니다.')
            self._set_status(f"새 판으로 바꾸지 못했습니다(다음에 다시): {err}")
            return
        self._set_status(f"새 판 {info['ver']}(으)로 바꿨습니다. 다시 엽니다...")
        self.after(800, self._restart_self)

    def _restart_self(self):
        import subprocess
        try:   # 2026-12-11: 업데이트로 다시 켤 때 프로그램 잠금을 다시 묻지 않게 10분짜리 통행증
            self._adm.upd_pass()
        except Exception:
            pass
        try:
            exe = sys.executable
            if os.name == 'nt' and exe.lower().endswith('python.exe'):
                w = exe[:-10] + 'pythonw.exe'
                if os.path.exists(w):
                    exe = w
            run = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'run.py')
            subprocess.Popen([exe, run], cwd=os.path.dirname(os.path.dirname(os.path.dirname(run))))
        except Exception as e:
            self._set_status(f"다시 열지 못했습니다. 프로그램을 닫고 다시 켜 주십시오: {e}")
            return
        self._on_close()

    # ---- USB 드라이버 안내 ----
    @staticmethod
    def _is_driver_err(e):
        t = f"{e!r} {e}"
        return ('WinUSB' in t or 'Operation not supported' in t or 'NotImplemented' in t
                or 'LIBUSB_ERROR_NOT_SUPPORTED' in t)

    def _zadig_path(self):
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        return os.path.join(root, 'tools', 'zadig', 'zadig-2.9.exe')

    def _driver_offer(self, force=False, checked=False):
        if getattr(self, '_drv_win', None) is not None:
            try:
                self._drv_win.lift(); return
            except Exception:
                pass
        if not force and getattr(self, '_drv_told', False):
            return
        self._drv_told = True
        if os.name == 'nt' and not checked:
            # Ver 0.35: RM200이 꽂혀 있고 드라이버가 아직 WinUSB 가 아닐 때만 Zadig 을 엶
            self._set_status("RM200 USB 드라이버 상태를 확인하는 중...")

            def chk():
                st = rm200_driver_state()
                self.after(0, lambda: self._driver_offer_after(st))
            threading.Thread(target=chk, daemon=True).start()
            return
        w = tk.Toplevel(self); self._drv_win = w
        w.title("USB 드라이버 바꾸기"); w.configure(bg='#ffffff'); w.transient(self)
        tk.Label(w, text="이 PC에서 RM200을 쓰려면 USB 드라이버를 한 번 바꿔야 합니다", bg='#ffffff',
                 fg='#c62828', font=('맑은 고딕', 13, 'bold')).pack(padx=18, pady=(14, 6), anchor='w')
        tk.Label(w, text="1. [지금 바꾸기]를 누르십시오. \"변경을 허용하시겠습니까?\"가 나오면 [예].\n"
                         "2. 뜨는 창(Zadig)에서 맨 위 칸이 RM200(또는 X-Rite)이고,\n"
                         "   그 아래 USB ID 칸이 0765  6001 인지 확인하십시오.\n"
                         "3. 맞을 때만 큰 단추 [Install Driver](또는 [Replace Driver])를 누르십시오. 1~2분 걸립니다.\n"
                         "4. 끝나면 그 창이 저절로 닫히고 이 프로그램이 기계에 연결됩니다.\n"
                         "PC마다 한 번만 하면 됩니다. 기계 자료는 건드리지 않습니다.",
                 bg='#ffffff', fg='#333', justify=tk.LEFT, font=('맑은 고딕', 11)).pack(padx=18, anchor='w')
        tk.Label(w, text="주의: 맨 위 칸이 마우스, 키보드, 블루투스, USB Receiver 처럼 RM200이 아니거나\n"
                         "USB ID가 0765 6001 이 아니면 절대 누르지 말고 Zadig 창을 닫으십시오.\n"
                         "(다른 장치를 바꾸면 그 장치가 멈춥니다)",
                 bg='#ffffff', fg='#c62828', justify=tk.LEFT,
                 font=('맑은 고딕', 11, 'bold')).pack(padx=18, pady=(8, 0), anchor='w')
        self._drv_state = tk.StringVar(value="")
        tk.Label(w, textvariable=self._drv_state, bg='#ffffff', fg='#1e6fd9',
                 font=('맑은 고딕', 11, 'bold')).pack(padx=18, pady=(8, 0), anchor='w')
        bf = tk.Frame(w, bg='#ffffff'); bf.pack(pady=12)
        tk.Button(bf, text="지금 바꾸기", command=self._driver_run, relief=tk.FLAT, bg='#1e6fd9', fg='white',
                  activebackground='#1557b0', activeforeground='white', cursor='hand2',
                  font=('맑은 고딕', 12, 'bold'), padx=18, pady=6).pack(side=tk.LEFT, padx=6)
        tk.Button(bf, text="닫기", command=self._driver_close, relief=tk.FLAT, padx=14, pady=4,
                  font=('맑은 고딕', 11), cursor='hand2').pack(side=tk.LEFT, padx=6)
        w.protocol("WM_DELETE_WINDOW", self._driver_close)

    def _driver_offer_after(self, st):
        if st == 'absent':
            self._set_status("RM200이 꽂혀 있지 않아 드라이버를 바꾸지 않았습니다")
            messagebox.showinfo("USB 드라이버", "RM200이 USB에 꽂혀 있지 않거나 꺼져 있습니다.\n"
                                "기계를 켜고 USB에 꽂은 뒤 다시 해 주십시오.\n\n"
                                "(RM200이 없을 때 바꾸면 다른 장치가 바뀔 수 있어 막았습니다)", parent=self)
            return
        if st == 'winusb':
            self._set_status("RM200 드라이버는 이미 맞습니다. USB만 다시 연결합니다")
            self._usb_reset()
            return
        self._driver_offer(force=True, checked=True)
        try:
            self._drv_state.set("" if st == 'need' else "드라이버 상태를 확인하지 못했습니다. 아래 빨간 글을 꼭 확인하십시오.")
        except Exception:
            pass

    # ---- Ver 0.35: 잘못 바뀐 USB 장치(마우스 등) 찾아 되돌리기 ----
    def _wrong_check(self, quiet=True):
        if os.name != 'nt' or getattr(self, '_wrong_busy', False):
            return
        self._wrong_busy = True

        def worker():
            devs = wrong_winusb_devices()
            self.after(0, lambda: self._wrong_found(devs, quiet))
        threading.Thread(target=worker, daemon=True).start()

    def _wrong_found(self, devs, quiet):
        self._wrong_busy = False
        if not devs:
            if not quiet:
                messagebox.showinfo("USB 장치 확인", "RM200 말고 드라이버가 잘못 바뀐 장치는 없습니다.", parent=self)
            return
        key = tuple(sorted(d['id'] for d in devs))
        if quiet and key == getattr(self, '_wrong_key', None) and time.time() - getattr(self, '_wrong_t', 0) < 60:
            return       # 같은 장치를 1분 안에 또 묻지 않음
        self._wrong_key, self._wrong_t = key, time.time()
        names = "\n".join(f"  · {d['name']}" for d in devs[:8])
        if messagebox.askyesno(
                "잘못 바뀐 USB 장치가 있습니다",
                "USB 드라이버 바꾸기(Zadig)가 RM200이 아닌 장치의 드라이버를 바꿔 놓았습니다.\n"
                "이 장치들이 지금 제대로 움직이지 않을 수 있습니다(마우스, 블루투스 등).\n\n"
                f"{names}\n\n"
                "[예]를 누르면 원래 윈도우 드라이버로 되돌립니다.\n"
                "\"변경을 허용하시겠습니까?\" 창이 뜨면 [예]를 누르십시오. RM200은 건드리지 않습니다.",
                parent=self):
            ok = restore_wrong_devices(devs)
            self._set_status("잘못 바뀐 장치를 되돌리는 중입니다(20초쯤). 끝나면 그 장치를 뽑았다 꽂으십시오."
                             if ok else "되돌리기를 시작하지 못했습니다")
            if ok:
                self.after(20000, lambda: self._wrong_check(quiet=False))

    def _driver_close(self):
        w = getattr(self, '_drv_win', None); self._drv_win = None
        if w is not None:
            try:
                w.destroy()
            except Exception:
                pass

    def _driver_run(self):
        # Ver 0.36: 누르는 순간 한 번 더 확인 — RM200이 꽂혀 있고 드라이버가 아직 아닐 때만
        if os.name == 'nt' and rm200_driver_state() in ('absent', 'winusb'):
            try:
                self._drv_state.set("지금은 RM200이 안 꽂혀 있거나 이미 드라이버가 맞아 Zadig 을 열지 않았습니다.")
            except Exception:
                pass
            return
        z = self._zadig_path()
        try:
            ini = os.path.join(os.path.dirname(z), 'zadig.ini')
            with open(ini, 'w', encoding='utf-8') as f:
                f.write("[general]\n  advanced_mode = false\n  exit_on_success = true\n  log_level = 2\n"
                        "[device]\n  list_all = false\n  include_hubs = false\n  trim_whitespaces = true\n"
                        "[driver]\n  default_driver = 0\n  extract_only = false\n")
        except Exception:
            pass
        ok = False
        try:
            if os.name == 'nt':
                import ctypes
                r = ctypes.windll.shell32.ShellExecuteW(None, 'open', z, None, os.path.dirname(z), 1)
                ok = int(r) > 32
        except Exception:
            ok = False
        self._drv_launched = ok
        try:
            self._drv_state.set("Zadig 창에서 [Install Driver]를 누르십시오. 끝나면 저절로 연결됩니다..."
                                if ok else "Zadig을 열지 못했습니다. 프로그램 폴더의 tools\\zadig 이 있는지 확인하십시오.")
        except Exception:
            pass
        self._auto_connect = True
        self._drv_wait(0)

    def _drv_wait(self, n):
        if self.connected:
            self._set_status("USB 드라이버를 바꿨고 기계에 연결했습니다")
            self.after(3000, self._wrong_check)
            try:
                self._drv_state.set("연결됐습니다. 이 창을 닫으셔도 됩니다.")
            except Exception:
                pass
            self.after(2500, self._driver_close)
            return
        if n % 5 == 4 and getattr(self, '_drv_launched', False):
            self._wrong_check()       # Ver 0.36: Zadig 이 다른 장치를 바꿨으면 바로 알려 되돌리게
        if n < 120 and getattr(self, '_drv_win', None) is not None:
            self.after(3000, lambda: self._drv_wait(n + 1))

    # ---- 설치 선택 ----
    def _install_first_ask(self):
        if os.environ.get('RM200_NO_INSTALL_ASK') or os.name != 'nt':
            return
        sd = os.path.join(os.path.dirname(os.path.abspath(PALETTES_FILE)), '.sync')
        flag = os.path.join(sd, 'installed')
        if os.path.exists(flag):
            try:
                old = open(flag).read().strip()
            except Exception:
                old = ''
            if old != APP_VERSION:
                try:
                    open(flag, 'w').write(APP_VERSION)
                    h = self._lnk_have()
                    if any(h.values()):
                        threading.Thread(target=lambda: self._make_shortcuts(h['desk'], h['start'], h['boot']),
                                         daemon=True).start()
                except Exception:
                    pass
            return
        try:
            os.makedirs(sd, exist_ok=True)
            open(flag, 'w').write(APP_VERSION)
        except Exception:
            pass
        if messagebox.askyesno("설치", "이 PC에 RM200 측색계를 설치하시겠습니까?\n"
                               "(바탕화면·시작 메뉴 바로가기를 만들고, 원하시면 컴퓨터 켤 때 같이 켭니다)",
                               parent=self):
            self._install_dialog()

    @staticmethod
    def _lnk_dirs():
        """Ver 0.70: 바로가기가 놓일 수 있는 곳(바탕화면·시작 메뉴·시작 프로그램)."""
        h = os.path.expanduser('~'); ap = os.environ.get('APPDATA', os.path.join(h, 'AppData', 'Roaming'))
        prog = os.path.join(ap, 'Microsoft', 'Windows', 'Start Menu', 'Programs')
        desk = [os.path.join(h, d) for d in ('Desktop', os.path.join('OneDrive', 'Desktop'), os.path.join('OneDrive', '바탕 화면'))]
        return {'desk': desk, 'start': [prog], 'boot': [os.path.join(prog, 'Startup')]}

    def _lnk_have(self):
        return {k: any(os.path.exists(os.path.join(d, 'RM200 측색계.lnk')) for d in L)
                for k, L in self._lnk_dirs().items()}

    def _install_simple(self):
        """Ver 0.72: 누르면 한 번만 묻고 [예]면 바로 바탕화면·시작 메뉴에 만든다."""
        have = any(self._lnk_have().values())
        q = "바탕화면에 애플리케이션을 설치하시겠습니까?"
        if have:
            q += "\n(이미 있는 아이콘은 새 아이콘으로 바뀝니다)"
        if not messagebox.askyesno("바탕화면에 바로가기", q, parent=self):
            return
        self._set_status("바탕화면에 바로가기를 만드는 중입니다...")

        res = []
        threading.Thread(target=lambda: res.append(self._make_shortcuts(True, True, False)), daemon=True).start()

        def wait(n=0):   # 화면은 멈추지 않고, 끝나면 알림 (다른 일꾼에서 화면을 건드리지 않음)
            if res:
                return self._install_done(res[0])
            if n < 600:
                self.after(200, lambda: wait(n + 1))
            else:
                self._install_done(False)
        wait()

    def _install_done(self, ok):
        if ok:
            self._set_status("바탕화면과 시작 메뉴에 RM200 측색계 아이콘을 만들었습니다.")
            messagebox.showinfo("바탕화면에 바로가기", "설치했습니다.\n바탕화면의 RM200 측색계 아이콘으로 여십시오.", parent=self)
        else:
            self._set_status("바로가기를 만들지 못했습니다.")
            messagebox.showinfo("바탕화면에 바로가기", "바로가기를 만들지 못했습니다.\n압축을 푼 폴더의 \"바탕화면_바로가기_만들기.bat\" 를 두 번 눌러 주십시오.", parent=self)

    def _sc_top(self):
        """Ver 0.75 (지침 37): 오른쪽 위 단추 → 설치하시겠습니까? → 고르기 창."""
        have = any(self._lnk_have().values())
        q = ("RM200 측색계 바로가기가 이미 있습니다.\n새 아이콘으로 바꾸시겠습니까?" if have
             else "RM200 측색계 바탕화면 바로가기를 설치하시겠습니까?")
        if messagebox.askyesno("📌 바탕화면 바로가기", q, parent=self):
            self._install_dialog(asked=True)

    def _install_dialog(self, asked=False):
        have = self._lnk_have()
        if any(have.values()) and not asked:
            if not messagebox.askyesno("바로가기", "RM200 측색계 바로가기가 이미 있습니다.\n새 아이콘으로 바꾸시겠습니까?", parent=self):
                return
        w = tk.Toplevel(self); w.title("설치 선택"); w.configure(bg='#ffffff'); w.transient(self)
        tk.Label(w, text="RM200 측색계 설치", bg='#ffffff', fg='#1e3a5f',
                 font=('맑은 고딕', 14, 'bold')).pack(padx=20, pady=(14, 8), anchor='w')
        v = {k: tk.BooleanVar(value=d) for k, d in
             (('desk', True), ('start', True), ('boot', bool(have.get('boot'))), ('task', True))}
        for k, txt in (('boot', "컴퓨터 켤 때 같이 시작"), ('start', "시작 화면 고정 (시작 메뉴에 넣고 고정해 봄)"),
                       ('task', "작업 표시줄 고정 (윈도우가 막으면 누를 곳을 알려 드림)"), ('desk', "바탕화면 바로가기")):
            tk.Checkbutton(w, text=txt, variable=v[k], bg='#ffffff', font=('맑은 고딕', 12),
                           anchor='w').pack(padx=24, anchor='w')
        msg = tk.StringVar(value="")
        tk.Label(w, textvariable=msg, bg='#ffffff', fg='#555', wraplength=420, justify=tk.LEFT,
                 font=('맑은 고딕', 9)).pack(padx=20, pady=(6, 0), anchor='w')

        def go():
            res = self._make_shortcuts(v['desk'].get(), v['start'].get() or v['task'].get(), v['boot'].get())
            if not v['boot'].get():
                for d in self._lnk_dirs()['boot']:
                    try:
                        os.remove(os.path.join(d, 'RM200 측색계.lnk'))
                    except Exception:
                        pass
            t = "만들었습니다." if res else "만들지 못했습니다."
            pins = self._pin_try(v['start'].get(), v['task'].get()) if res else {}
            if v['start'].get():
                t += "\n시작 화면 고정: " + ("했습니다." if pins.get('S') else
                      "윈도우가 막았습니다. 시작 → 모든 앱 → RM200 측색계 오른쪽 클릭 → [시작 화면에 고정]을 눌러 주십시오.")
            if v['task'].get():
                t += "\n작업 표시줄 고정: " + ("했습니다." if pins.get('B') else
                      "윈도우가 프로그램이 직접 하는 것을 막아 두었습니다. "
                      "바탕화면의 RM200 측색계 아이콘을 오른쪽 클릭 → [작업 표시줄에 고정]을 눌러 주십시오 (윈도우 11은 [추가 옵션 표시] 안).")
            msg.set(t)
            b.config(text="닫기", command=w.destroy)
        b = tk.Button(w, text="설치", command=go, relief=tk.FLAT, bg='#1e6fd9', fg='white',
                      activebackground='#1557b0', activeforeground='white', cursor='hand2',
                      font=('맑은 고딕', 12, 'bold'), padx=20, pady=5)
        b.pack(pady=12)

    def _pin_try(self, start, bar):
        """Ver 0.75: 시작 메뉴 바로가기로 시작 화면·작업 표시줄 고정을 해 본다. 결과 {'S':bool,'B':bool}."""
        if os.name != 'nt' or not (start or bar):
            return {}
        import base64, subprocess
        ps = ("$p=Join-Path ([Environment]::GetFolderPath('Programs')) 'RM200 측색계.lnk';"
              "function Pin($re){try{$v=@((New-Object -ComObject Shell.Application).Namespace((Split-Path $p)).ParseName((Split-Path $p -Leaf)).Verbs()|"
              "?{($_.Name -replace '&','') -match $re});if($v.Count){$v[0].DoIt();return 1}}catch{};0};"
              + ("$a=Pin '시작 화면에 고정|Pin to Start';" if start else "$a=0;")
              + ("$b=Pin '작업 표시줄에 고정|Pin to taskbar';" if bar else "$b=0;")
              + "Write-Output (\"S$a B$b\")")
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand",
                                base64.b64encode(ps.encode('utf-16-le')).decode()],
                               creationflags=0x08000000, timeout=40, capture_output=True, text=True)
            o = r.stdout or ''
            return {'S': 'S1' in o, 'B': 'B1' in o}
        except Exception:
            return {}

    def _make_shortcuts(self, desk, start, boot):
        if os.name != 'nt':
            return False
        import base64, subprocess
        app = os.path.dirname(os.path.abspath(__file__))
        root = os.path.dirname(os.path.dirname(app))
        pyw = os.path.join(root, 'tools', 'python', 'pythonw.exe')
        run = os.path.join(app, 'run.py')
        icon = os.path.join(app, 'rm200color.ico')
        dirs = []
        if desk:
            dirs.append("[Environment]::GetFolderPath('Desktop')")
        if start:
            dirs.append("[Environment]::GetFolderPath('Programs')")
        if boot:
            dirs.append("[Environment]::GetFolderPath('Startup')")
        if not dirs:
            return True
        q = lambda x: x.replace("'", "''")
        ps = ("$sh=New-Object -ComObject WScript.Shell;"
              f"foreach($d in @({','.join(dirs)})){{"
              "Remove-Item -LiteralPath (Join-Path $d 'RM200 색 비교기.lnk') -ErrorAction SilentlyContinue;"
              "$s=$sh.CreateShortcut((Join-Path $d 'RM200 측색계.lnk'));"
              f"$s.TargetPath='{q(pyw)}';$s.Arguments='\"{q(run)}\"';$s.WorkingDirectory='{q(root)}';"
              f"$s.IconLocation='{q(icon)},0';$s.Description='RM200 측색계';$s.Save()}}")
        enc = base64.b64encode(ps.encode('utf-16-le')).decode()
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", enc],
                               creationflags=0x08000000, timeout=60)
            try:   # Ver 0.70: 예전 아이콘 그림이 남지 않게 윈도우 아이콘 기억을 새로 고침
                subprocess.run(["ie4uinit.exe", "-show"], creationflags=0x08000000, timeout=20)
            except Exception:
                pass
            return r.returncode == 0
        except Exception:
            return False

    # ---- 5초 누르기로 이름 바꾸기 ----
    def _hold_bind(self, tree):
        tree.bind('<ButtonPress-1>', lambda e: self._hold_start(tree, e), add='+')
        tree.bind('<ButtonRelease-1>', lambda e: self._hold_stop(), add='+')
        tree.bind('<B1-Motion>', lambda e: self._hold_move(e), add='+')

    def _hold_start(self, tree, e):
        self._hold_stop()
        iid = tree.identify_row(e.y)
        if not iid:
            return
        self._hold = {'tree': tree, 'iid': iid, 't0': time.time(), 'xy': (e.x_root, e.y_root)}
        self._hold_tick()

    def _hold_move(self, e):
        h = getattr(self, '_hold', None)
        if h and (abs(e.x_root - h['xy'][0]) > 12 or abs(e.y_root - h['xy'][1]) > 12):
            self._hold_stop()

    def _hold_stop(self):
        h = getattr(self, '_hold', None)
        self._hold = None
        if h and h.get('aid'):
            try:
                self.after_cancel(h['aid'])
            except Exception:
                pass
            self._set_status("")

    def _hold_tick(self):
        h = getattr(self, '_hold', None)
        if not h:
            return
        el = time.time() - h['t0']
        if el >= 5.0:
            self._hold = None
            self._set_status("")
            self._hold_fire(h['tree'], h['iid'])
            return
        n = int(el / 0.5)
        self._set_status("이름 바꾸기: 계속 누르고 계십시오 " + "■" * n + "□" * (10 - n))
        h['aid'] = self.after(250, self._hold_tick)

    def _hold_fire(self, tree, iid):
        name = iid
        try:
            vals = tree.item(iid, 'values')
            if iid not in self.palettes and vals:
                name = vals[-1]
        except Exception:
            pass
        if name not in self.palettes:
            return
        try:
            self.palettes_tab_selector_var.set(name)
            self._refresh_palette_entries()
        except Exception:
            pass
        before = set(self.palettes)
        self._on_palette_rename()
        after = set(self.palettes)
        if before != after:
            new = (after - before)
            new = sorted(new, key=len)[0] if new else None
            if new:
                self._rename_hist = getattr(self, '_rename_hist', []) + [(name, new)]
                self._set_status(f"'{name}' → '{new}' (되돌리려면 도구 메뉴 → 이름 바꾸기 되돌리기)")

    def _rename_undo(self):
        hist = getattr(self, '_rename_hist', [])
        if not hist:
            messagebox.showinfo("되돌리기", "되돌릴 이름 바꾸기가 없습니다.", parent=self)
            return
        old, new = hist.pop()
        if new not in self.palettes or old in self.palettes:
            return
        items = list(self.palettes.items()); self.palettes = {}
        for k, val in items:
            if k == new:
                k = old
            elif k.startswith(new + '/'):
                k = old + k[len(new):]
            self.palettes[k] = val
        self._save_palettes(); self._refresh_palette_list()
        try:
            self.palettes_tab_selector_var.set(old); self._refresh_palette_entries()
        except Exception:
            pass
        self._set_status(f"이름을 '{old}'(으)로 되돌렸습니다")

    # ---- Ver 0.25: 키보드로 기계 단추 + 기계 설정 한눈에 ----
    def _remote_key_event(self, e, code):
        w = e.widget
        try:
            cls = w.winfo_class()
        except Exception:
            return
        if cls in ('Entry', 'TEntry', 'Text', 'Treeview', 'TCombobox', 'Listbox', 'Spinbox', 'TSpinbox'):
            return
        try:
            top = w.winfo_toplevel()
        except Exception:
            top = None
        P = None
        wp = getattr(self, '_rm_win_panel', None)
        if wp and top is getattr(self, '_remote_win', None):
            P = wp
        elif top is self and self._rm_tab_visible():
            P = getattr(self, '_rm_tab_panel', None)
        if P is None:
            return
        self._remote_press(P, code)
        return 'break'

    DEVMENU_ROWS = [('fw', '펌웨어 · 모델'), ('sn', '일련번호'), ('bat', '배터리'), ('ap', '조리개(측정 구멍)'),
                    ('time', '기계 시각'), ('cal', '교정(0점)'), ('cnt', '측정 기록 수'), ('temp', '온도'),
                    ('de', 'ΔE 설정값'), ('fd', '켜진 팬덱(색 견본 책)')]

    def _devmenu_build(self, parent):
        tk.Label(parent, text="기계 설정 한눈에 (PC에서 읽기)", bg='#ffffff', fg='#1e3a5f',
                 font=('맑은 고딕', 12, 'bold')).pack(anchor='w')
        tv = ttk.Treeview(parent, columns=('k', 'v'), show='headings', height=len(self.DEVMENU_ROWS))
        tv.heading('k', text='항목'); tv.heading('v', text='값')
        tv.column('k', width=150, anchor='w'); tv.column('v', width=330, anchor='w')
        for key, label in self.DEVMENU_ROWS:
            tv.insert('', tk.END, iid=key, values=(label, '-'))
        tv.pack(fill=tk.X, pady=(6, 6))
        self._devmenu_tv = tv
        row = tk.Frame(parent, bg='#ffffff'); row.pack(anchor='w', pady=(0, 6))

        def b(txt, cmd, color='#1e6fd9'):
            tk.Button(row, text=txt, command=cmd, relief=tk.FLAT, bg=color, fg='white',
                      activebackground='#1557b0', activeforeground='white', cursor='hand2',
                      font=('맑은 고딕', 10, 'bold'), padx=8, pady=3).pack(side=tk.LEFT, padx=(0, 6))
        b("다시 읽기", self._devmenu_read)
        b("조리개 바꾸기", lambda: self._tab_go('기계 정보'), '#455a64')
        b("기계 시각 맞추기", self._on_sync_time, '#455a64')
        row = tk.Frame(parent, bg='#ffffff'); row.pack(anchor='w', pady=(0, 6))
        b("팬덱 켜기·끄기", lambda: self._tab_go('팬덱'), '#455a64')
        b("0점 맞추기", self._auto_calibrate, '#455a64')
        tk.Label(parent, text="기계 안의 설정(언어, 밝기, 소리, 꺼짐 시간 등)은 PC에서 바로 바꾸는 명령이 없습니다.\n"
                              "왼쪽 기계 화면을 보면서 단추나 키보드로 기계의 설정 메뉴에 들어가 바꾸면 됩니다.\n"
                              "PC 명령이 있는 조리개, 기계 시각, 팬덱 켜기·끄기는 위 단추로 바꿉니다(바꾸기 전에 확인을 묻습니다).",
                 bg='#ffffff', fg='#555', justify=tk.LEFT, wraplength=480,
                 font=('맑은 고딕', 9)).pack(anchor='w')
        self._devmenu_auto = False

    def _devmenu_read(self):
        if not self.connected or getattr(self, '_devmenu_busy', False):
            return
        self._devmenu_busy = True
        tv = self._devmenu_tv

        def worker():
            v = {}

            def g(key, fn):
                try:
                    with rm.LOCK:
                        v[key] = fn()
                except Exception as e:
                    v[key] = f"읽지 못함 ({e})"
            g('fw', lambda: (rm.GetFWInfo() or '').strip())
            g('sn', rm.GetSerialNum)
            g('bat', rm.GetBatteryState)
            g('ap', rm.GetAperture)
            g('time', rm.GetTimeString)
            g('cal', lambda: (rm.GetCalibrationState(), rm.GetTimeToCalibExpired()))
            g('cnt', rm.GetNumberOfEntries)
            g('temp', rm.MeasureTemperature)
            g('de', rm.GetDeltaEParameter)
            g('fd', rm.GetFandecks)
            self.after(0, lambda: show(v))

        def fmt(key, x):
            if isinstance(x, str) and x.startswith('읽지 못함'):
                return x
            try:
                if key == 'bat' and isinstance(x, (list, tuple)):
                    return f"{x[0]}% ({x[1]:.2f} V)"
                if key == 'ap':
                    return {0: '작게', 1: '보통', 2: '크게/자동'}.get(x, str(x))
                if key == 'cal':
                    return "교정 됨" if x[0] == 1 and x[1] not in (0, None) else "교정 필요"
                if key == 'temp' and isinstance(x, (int, float)):
                    return f"{x:.1f} ℃"
                if key == 'fd' and isinstance(x, list):
                    on = [f[0] for f in x if len(f) > 1 and f[1] in (1, 2)]
                    return f"{len(on)}/{len(x)}개: " + ", ".join(on)
                if isinstance(x, (list, tuple)):
                    return ", ".join(str(y) for y in x)
            except Exception:
                pass
            return '-' if x is None else str(x)

        def show(v):
            self._devmenu_busy = False
            for key, label in self.DEVMENU_ROWS:
                try:
                    tv.item(key, values=(label, fmt(key, v.get(key))))
                except Exception:
                    pass
            self._set_status("기계 설정을 읽었습니다")
        threading.Thread(target=worker, daemon=True).start()

    # ---- Ver 0.24: USB 다시 연결 (선을 뽑았다 꽂은 것처럼) ----
    def _usb_auto_ok(self):
        """저절로 다시 연결은 1분에 한 번만."""
        if getattr(self, '_usb_resetting', False) or self.busy:
            return False
        return time.time() - getattr(self, '_usb_auto_t', 0) > 60

    def _usb_windows_restart(self):
        """윈도우에서 장치를 껐다 켬(장치 관리자의 '사용 안 함 → 사용'과 같음). 관리자 허락 창이 뜸."""
        if os.name != 'nt':
            return False
        import base64, ctypes
        ps = ("$d = Get-PnpDevice -PresentOnly | Where-Object { $_.InstanceId -like 'USB\\VID_0765&PID_6001*' }; "
              "foreach ($x in $d) { Disable-PnpDevice -InstanceId $x.InstanceId -Confirm:$false; "
              "Start-Sleep -Seconds 2; Enable-PnpDevice -InstanceId $x.InstanceId -Confirm:$false }")
        enc = base64.b64encode(ps.encode('utf-16le')).decode('ascii')
        try:
            r = ctypes.windll.shell32.ShellExecuteW(None, 'runas', 'powershell.exe',
                                                    f'-NoProfile -WindowStyle Hidden -EncodedCommand {enc}',
                                                    None, 0)
            return int(r) > 32
        except Exception:
            return False

    def _usb_reset(self, auto=False):
        if getattr(self, '_usb_resetting', False) or self.busy:
            return
        self._usb_resetting = True
        if auto:
            self._usb_auto_t = time.time()
        self._set_busy(True, "USB를 다시 연결하는 중입니다(선을 뽑았다 꽂은 것처럼)...")
        log = self._meas_log

        def ping():
            try:
                return bool(rm.Ping())
            except Exception:
                return False

        def worker():
            how = None
            log("[USB 다시 연결] " + ("저절로" if auto else "단추"))
            try:
                rm.ResetUsb()
                if ping():
                    how = 'usb'
            except Exception as e:
                log(f"  1단계(USB 초기화) 실패 {e!r}")
            if how is None and not auto and self._usb_windows_restart():
                log("  2단계: 윈도우 장치 껐다 켜기")
                for _ in range(10):
                    time.sleep(1.5)
                    try:
                        rm.Connect()
                        if ping():
                            how = 'pnp'
                            break
                    except Exception:
                        pass
            log("  결과 " + (how or "실패"))
            self.after(0, lambda: done(how))

        def done(how):
            self._usb_resetting = False
            self._set_busy(False)
            self._hb_n = 0
            if how:
                self.connected = True
                self._hb_fail = 0
                self._last_ok = time.time()
                self._led_state = 'ok'
                self._update_status_bar(extra="USB를 다시 연결했습니다")
                self._set_status("USB를 다시 연결했습니다")
                try:
                    self._refresh_file_info_async()
                except Exception:
                    pass
            else:
                self.connected = False
                self._led_state = 'off'
                self._set_status("USB를 다시 연결하지 못했습니다")
                if not auto:
                    messagebox.showwarning(
                        "USB 다시 연결",
                        "PC에서 USB를 다시 붙이지 못했습니다.\n\n"
                        "USB 선을 기계에서 뽑았다가 다시 꽂아 주십시오.\n"
                        "꽂으면 저절로 연결됩니다.", parent=self)
        threading.Thread(target=worker, daemon=True).start()

    # ---- Ver 0.23: PC에서 0점 맞추기(교정) ----
    def _auto_calibrate(self, need=False):
        if not self.connected:
            messagebox.showinfo("0점 맞추기", "기계가 연결되어 있지 않습니다.")
            return
        w = getattr(self, '_cal_win', None)
        if w is not None:
            try:
                w.lift(); return
            except Exception:
                pass
        w = tk.Toplevel(self); self._cal_win = w
        w.title("교정이 필요합니다" if need else "0점 맞추기(교정)")
        w.configure(bg='#ffffff'); w.transient(self)
        C = {'run': False, 'alive': True}
        self._cal_C = C
        # Ver 0.40: PC가 기계 단추를 대신 누르는 0점 맞추기는 뺌(대표님 지시). 기계 단추로 하시는 동안
        # 기계 화면을 보여 주고, 끝났는지 PC가 살펴 알려 줌(기계로는 읽기만 보냄).
        tk.Label(w, text=("기계가 교정(0점 맞추기)을 원합니다" if need else "0점 맞추기(교정)"),
                 bg='#ffffff', fg='#c62828' if need else '#1e3a5f',
                 font=('맑은 고딕', 14, 'bold')).pack(padx=18, pady=(14, 4), anchor='w')
        tk.Label(w, text="1. 덮개를 닫아 기계를 흰 교정판 위에 둡니다.\n"
                         "2. 기계 위쪽 빨간 단추를 한 번 누르십시오.\n"
                         "3. 끝나면 이 창에 \"0점 맞추기 끝\"이 나오고 저절로 닫힙니다.\n"
                         "   (기계에 경고가 뜨면 USB 선을 잠깐 빼고 누른 뒤 다시 꽂으십시오)",
                 bg='#ffffff', fg='#333', justify=tk.LEFT,
                 font=('맑은 고딕', 11)).pack(padx=18, pady=(0, 8), anchor='w')
        body = tk.Frame(w, bg='#ffffff'); body.pack(padx=18, pady=4, anchor='w')
        C['canvas'] = tk.Canvas(body, width=LCD_W, height=LCD_H, bg='#222',
                                highlightthickness=1, highlightbackground='#888')
        C['canvas'].pack(side=tk.LEFT)
        right = tk.Frame(body, bg='#ffffff'); right.pack(side=tk.LEFT, padx=(16, 0), fill=tk.Y)
        C['state'] = tk.StringVar(value="기계 위 빨간 단추를 눌러 주십시오.\n끝나는 것을 기다리는 중...")
        C['lbl'] = tk.Label(right, textvariable=C['state'], bg='#ffffff', fg='#1e3a5f', wraplength=300,
                            justify=tk.LEFT, font=('맑은 고딕', 12, 'bold'))
        C['lbl'].pack(anchor='w', pady=(4, 10))
        C['rb'] = tk.Button(right, text="기계 다시 켜기 (처음 화면으로)", command=lambda: self._cal_reboot(C),
                            font=('맑은 고딕', 11, 'bold'), bg='#455a64', fg='white', relief=tk.FLAT,
                            activebackground='#37474f', activeforeground='white', cursor='hand2',
                            padx=12, pady=4)
        C['rb'].pack(anchor='w', pady=(10, 0))
        tk.Button(w, text="닫기", command=self._cal_close, relief=tk.FLAT, padx=16, pady=3,
                  font=('맑은 고딕', 11), cursor='hand2').pack(pady=(8, 12))
        w.protocol("WM_DELETE_WINDOW", self._cal_close)
        self._cal_peek(C)
        self.after(2000, lambda: self._cal_watch(C, None))

    def _cal_watch(self, C, left0):
        """Ver 0.40: 기계 단추로 교정하는 동안 2초마다 기계 화면과 남은 시간을 읽어 끝났는지 봄(읽기만)."""
        if not C.get('alive'):
            return
        if C.get('run') or self.busy:
            self.after(2000, lambda: self._cal_watch(C, left0))
            return

        def worker():
            lcd = cs = left = None
            try:
                with rm.LOCK:
                    lcd = rm.GetLcdData()
                    cs = rm.GetCalibrationState()
                    left = rm.GetTimeToCalibExpired()
            except Exception:
                pass
            self.after(0, lambda: fin(lcd, cs, left))

        def fin(lcd, cs, left):
            if not C.get('alive'):
                return
            self._cal_draw(C, lcd)
            ok_left = left is not None and 0 < left < 2 ** 31
            # 끝남 = 남은 시간이 새로 생김(기한 지남 → 양수) 또는 남은 시간이 다시 늘어남(다시 교정)
            if left0 is not None and ok_left and (not (0 < left0 < 2 ** 31) or left > left0 + 5):
                self._show_calib(1, left)
                C['state'].set("0점 맞추기 끝. 이제 측정하면 됩니다."); C['lbl'].config(fg='#2e7d32')
                self._set_status("0점 맞추기(교정)를 마쳤습니다")
                self._meas_log(f"[0점 맞추기] 기계 단추로 끝남, 남은 {left}초")
                self.after(2500, self._cal_close)
                return
            if ok_left:
                C['state'].set(f"지금은 교정되어 있습니다 ({left // 60}분 남음).\n"
                               "다시 하시려면 기계 위 빨간 단추를 누르십시오.")
            base = left if left is not None else left0
            self.after(2000, lambda: self._cal_watch(C, base))
        threading.Thread(target=worker, daemon=True).start()

    def _cal_reboot(self, C):
        if C.get('run') or self.busy:
            return
        C['run'] = True
        self._set_busy(True, "기계를 다시 켜는 중입니다(10초쯤)...")
        C['state'].set("기계를 다시 켜는 중입니다(10초쯤)...")

        def worker():
            ok = self._reboot_device()
            lcd = None
            try:
                time.sleep(1.5)
                with rm.LOCK:
                    lcd = rm.GetLcdData()
            except Exception:
                pass

            def done():
                self._set_busy(False); C['run'] = False; self._hb_n = 0
                if not C.get('alive'):
                    return
                self._cal_draw(C, lcd)
                C['state'].set("다시 켰습니다. 처음 화면입니다." if ok
                               else "다시 켠 뒤 연결하지 못했습니다. [USB 다시 연결]을 누르시거나 USB 선을 확인하십시오.")
            self.after(0, done)
        threading.Thread(target=worker, daemon=True).start()

    def _cal_close(self):
        C = getattr(self, '_cal_C', None)
        if C:
            C['alive'] = False
        w = getattr(self, '_cal_win', None); self._cal_win = None
        if w is not None:
            try:
                w.destroy()
            except Exception:
                pass

    def _cal_manual(self):
        self._cal_close()
        try:
            self._notebook.select(self._rm_tab_id)
        except Exception:
            self._open_remote(calib=True)

    def _cal_draw(self, C, lcd):
        if not C.get('alive') or not lcd:
            return
        try:
            C['img'] = ImageTk.PhotoImage(lcd_image(lcd))
            C['canvas'].delete('all')
            C['canvas'].create_image(0, 0, anchor='nw', image=C['img'])
        except Exception:
            pass

    def _cal_peek(self, C):
        """시작 전 기계 화면 한 번 보여 주기."""
        def worker():
            lcd = None
            try:
                with rm.LOCK:
                    lcd = rm.GetLcdData()
            except Exception:
                pass
            self.after(0, lambda: self._cal_draw(C, lcd))
        threading.Thread(target=worker, daemon=True).start()

    def _cal_start(self, C):
        if C.get('run') or self.busy:
            return
        C['run'] = True
        C['started'] = False; C['left0'] = None
        C['go'].config(state=tk.DISABLED, text="맞추는 중...")
        self._set_busy(True, "0점 맞추기(교정) 중입니다. 기계를 움직이지 마십시오")

        def say(t, color='#1e3a5f'):
            self.after(0, lambda: (C['state'].set(t), C['lbl'].config(fg=color)) if C.get('alive') else None)

        def look():
            lcd = None
            try:
                with rm.LOCK:
                    lcd = rm.GetLcdData()
            except Exception:
                pass
            self.after(0, lambda: self._cal_draw(C, lcd))
            return lcd

        def calibrated():
            try:
                with rm.LOCK:
                    cs = rm.GetCalibrationState()
                    left = rm.GetTimeToCalibExpired()
            except Exception:
                return None, None, None
            # Ver 0.38: 실제 기계는 교정이 끝나도 상태 값이 몇 초 늦게 1이 됨. 남은 시간이 새로 양수(약 1시간)로
            # 바뀌면 끝난 것으로 봄(실제 기록: 상태 0, 남은 값 3599 → 곧 상태 1).
            ok_left = left is not None and 0 < left < 2 ** 31
            fresh = ok_left and (C.get('left0') is None or not (0 < C['left0'] < 2 ** 31) or left > C['left0'])
            return ((cs == 1 and ok_left) or (C.get('started') and fresh)), cs, left

        def worker():
            ok = False
            log = self._meas_log
            log("[0점 맞추기] 시작")
            try:
                done, cs, left = calibrated()
                C['left0'] = left
                log(f"  처음 교정 상태 {cs!r}, 남은 값 {left!r}")
                # Ver 0.28: 실제 기계에서 가운데 단추가 메뉴로 들어가 버려, PC는 옆 측정 단추만 누름.
                shots = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(PALETTES_FILE))), "교정_화면기록")
                stamp = time.strftime('%Y%m%d_%H%M%S')

                def keep(lcd, tag):
                    try:
                        os.makedirs(shots, exist_ok=True)
                        lcd_image(lcd).save(os.path.join(shots, f"{stamp}_{tag}.png"))
                    except Exception:
                        pass
                lcd = look()
                if lcd:
                    keep(lcd, "0_시작")
                # Ver 0.28: 먼저 기계를 다시 켜서 처음 화면에서 시작(메뉴·경고 창 정리, USB 다시 연결)
                say("기계를 다시 켜서 처음 화면으로 돌리는 중입니다(10초쯤)...")
                log("  시작 전 기계 다시 켜기")
                if not self._reboot_device():
                    log("  다시 켠 뒤 연결 실패")
                    raise RuntimeError("기계를 다시 켠 뒤 연결하지 못했습니다. USB 선을 확인해 주십시오")
                time.sleep(2.0)
                lcd = look()
                if lcd:
                    keep(lcd, "0_다시켠뒤")
                # Ver 0.32: 0.31 키 8 → 실제 기계 오류 0027. 0.29 옆 측정(7835)은 이 화면이 받지 않음.
                # 이번에는 빨간 단추를 "누르고 있기(7) → 놓기(6)" 한 번만. 경고가 뜨면 바로 멈춤.
                for i, how in enumerate(('red',)):
                    if not C.get('alive'):
                        break
                    if lcd and lcd_has_alert(lcd):
                        log("  기계 화면에 경고 창 → 멈춤(PC는 단추를 누르지 않음)")
                        C['why'] = 'alert'
                        break
                    say("교정판을 재는 중입니다(빨간 단추 누르기)...")
                    log("  위 빨간 단추: 누르고 있기(780f 키 7) → 놓기(키 6)")
                    C['started'] = True
                    with rm.LOCK:
                        rm.REMOTE_KEYS = True
                        try:
                            r = rm.PressRedButton()
                        finally:
                            rm.REMOTE_KEYS = False
                    log(f"  기계 대답 {r!r}")
                    time.sleep(0.8)
                    lcd = look()
                    if lcd:
                        keep(lcd, f"{i + 1}_바로뒤")
                    if lcd and lcd_has_alert(lcd):
                        log("  누른 바로 뒤 경고 창 → 멈춤")
                        C['why'] = 'alert'
                        break
                    t0 = time.time()
                    n = 0
                    while time.time() - t0 < 20 and C.get('alive'):
                        time.sleep(1.5)
                        lcd = look()
                        n += 1
                        if lcd and n in (1, 3, 6):
                            keep(lcd, f"{i + 1}_{n}")
                        done, cs, left = calibrated()
                        if done:
                            break
                    log(f"  교정 상태 {cs!r}, 남은 값 {left!r}")
                    if done:
                        ok = True
                        break
            except Exception as e:
                log(f"  오류 {e!r}")
                say(f"오류: {e}", '#c62828')
            finally:
                rm.REMOTE_KEYS = False
            if not ok and C.get('alive'):
                # 끝나지 않았으면 기계를 다시 켜서 처음 화면으로 돌려놓음
                say("끝나지 않아 기계를 다시 켜서 처음 화면으로 돌리는 중입니다...")
                log("  실패 → 기계 다시 켜기")
                try:
                    self._reboot_device()
                    time.sleep(1.5)
                    look()
                except Exception:
                    pass
            log("[0점 맞추기] " + ("끝(성공)" if ok else "끝나지 않음"))

            def fin():
                self._set_busy(False)
                C['run'] = False
                try:
                    with rm.LOCK:
                        cs2 = rm.GetCalibrationState(); left2 = rm.GetTimeToCalibExpired()
                    self._show_calib(1 if ok else cs2, left2)   # 상태 값이 늦게 바뀌는 기계
                except Exception:
                    pass
                if not C.get('alive'):
                    return
                if ok:
                    C['state'].set("0점 맞추기 끝. 이제 측정하면 됩니다."); C['lbl'].config(fg='#2e7d32')
                    C['go'].config(text="끝났습니다", state=tk.DISABLED, bg='#2e7d32')
                    self._set_status("0점 맞추기(교정)를 마쳤습니다")
                else:
                    C['state'].set("PC로는 끝나지 않았습니다. PC는 더 누르지 않았습니다.\n"
                                   "손으로 하기: USB 선을 잠깐 빼고, 덮개를 닫은 채 "
                                   "기계 위 빨간 단추를 한 번 누르십시오. 끝나면 다시 꽂으십시오."
                                   + ("\n(기계 화면에 경고 창이 떠서 멈췄습니다)" if C.get('why') == 'alert' else ""))
                    C['lbl'].config(fg='#c62828')
                    C['go'].config(text="다시 해 보기", state=tk.NORMAL)
                    self._set_status("0점 맞추기가 끝나지 않았습니다")
            self.after(0, fin)
        threading.Thread(target=worker, daemon=True).start()

    # ---- Ver 0.19/0.22: 기계 원격 단추 (따로 뜨는 창 + "기계 화면" 칸 안 단추판) ----
    def _rm_build(self, parent, head):
        """원격 단추판 하나를 parent 안에 만들고 그 판의 상태 dict 를 돌려줌."""
        P = {'last': 0.0, 'reading': False, 'alive': True}
        tk.Label(parent, text=head, bg='#ffffff', fg='#1e3a5f', justify=tk.LEFT,
                 font=('맑은 고딕', 11, 'bold')).pack(padx=14, pady=(12, 6), anchor='w')
        body = tk.Frame(parent, bg='#ffffff'); body.pack(padx=14, pady=6, anchor='w')
        P['canvas'] = tk.Canvas(body, width=LCD_W * 2, height=LCD_H * 2, bg='#222',
                                highlightthickness=1, highlightbackground='#888')
        P['canvas'].pack(side=tk.LEFT)
        P['canvas'].bind('<MouseWheel>', lambda e: self._remote_press(P, 2 if e.delta > 0 else 3))
        P['canvas'].bind('<Button-4>', lambda e: self._remote_press(P, 2))
        P['canvas'].bind('<Button-5>', lambda e: self._remote_press(P, 3))
        P['canvas'].create_text(LCD_W, LCD_H, text="기계 화면 읽는 중", fill='#ddd',
                                font=('맑은 고딕', 12))
        pad = tk.Frame(body, bg='#ffffff'); pad.pack(side=tk.LEFT, padx=(18, 0))
        P['btns'] = []

        def kb(txt, key, r, c, big=False):
            b = tk.Button(pad, text=txt, width=6 if not big else 8, height=2,
                          command=lambda: self._remote_press(P, key), relief=tk.RAISED,
                          font=('맑은 고딕', 12, 'bold'), bg='#eef1f6', activebackground='#1e6fd9',
                          activeforeground='white', cursor='hand2', state=tk.DISABLED)
            b.grid(row=r, column=c, padx=4, pady=4)
            P['btns'].append(b)
        kb("▲\n위", 2, 0, 1); kb("◀\n왼쪽", 4, 1, 0); kb("●\n가운데", 1, 1, 1, big=True)
        kb("▶\n오른쪽", 5, 1, 2); kb("▼\n아래", 3, 2, 1)
        mb = tk.Button(pad, text="측정 명령 보내기\n(처음 화면에서 측정)", command=lambda: self._remote_measure(P),
                       relief=tk.RAISED, font=('맑은 고딕', 11, 'bold'), bg='#e65100', fg='white',
                       activebackground='#bf4300', activeforeground='white', cursor='hand2',
                       state=tk.DISABLED, height=2)
        mb.grid(row=6, column=0, columnspan=3, sticky='we', padx=4, pady=(4, 4))
        P['btns'].append(mb)
        P['state'] = tk.StringVar(value="기계 화면이 보이면 단추가 켜집니다")
        tk.Label(pad, textvariable=P['state'], bg='#ffffff', fg='#555', wraplength=230,
                 justify=tk.LEFT, font=('맑은 고딕', 9)).grid(row=7, column=0, columnspan=3, pady=(8, 0))
        return P

    def _open_remote(self, calib=False):
        if not self.connected:
            messagebox.showinfo("기계 원격 단추", "기계가 연결되어 있지 않습니다.")
            return
        w = getattr(self, '_remote_win', None)
        if w is not None:
            try:
                w.lift()
                return
            except Exception:
                pass
        w = tk.Toplevel(self)
        self._remote_win = w
        w.title("기계 원격 단추")
        w.configure(bg='#ffffff')
        w.transient(self)
        head = ("교정하기: 덮개를 닫아 흰 교정판 위에 두고 기계 위 빨간 단추를 누르십시오."
                if calib else
                "왼쪽은 지금 기계 화면입니다(1초마다 새로 고침).\n"
                "화면을 보면서 오른쪽 단추를 누르면 기계 단추를 누른 것과 같습니다.")
        P = self._rm_build(w, head)
        P['win'] = w
        self._rm_win_panel = P
        tk.Button(w, text="닫기", command=self._close_remote, relief=tk.FLAT, padx=16, pady=3,
                  font=('맑은 고딕', 11), cursor='hand2').pack(pady=(4, 12))
        w.protocol("WM_DELETE_WINDOW", self._close_remote)
        self._remote_poll(P)

    # 예전 이름(시험·다른 곳에서 씀)
    @property
    def _rm_btns(self):
        P = getattr(self, '_rm_win_panel', None) or getattr(self, '_rm_tab_panel', None)
        return P['btns'] if P else []

    @property
    def _rm_state(self):
        P = getattr(self, '_rm_win_panel', None) or getattr(self, '_rm_tab_panel', None)
        return P['state']

    def _close_remote(self):
        P = getattr(self, '_rm_win_panel', None)
        if P:
            P['alive'] = False
        self._rm_win_panel = None
        self._rm_keys_update()
        w = getattr(self, '_remote_win', None)
        self._remote_win = None
        if w is not None:
            try:
                w.destroy()
            except Exception:
                pass

    def _rm_panel_fresh(self, P):
        return P and P.get('alive') and (time.time() - P['last']) < 3.0

    def _rm_keys_update(self):
        """원격 누르기는 화면이 막 보인 단추판이 하나라도 있을 때만 허용."""
        panels = [getattr(self, '_rm_win_panel', None)]
        tp = getattr(self, '_rm_tab_panel', None)
        if tp and self._rm_tab_visible():
            panels.append(tp)
        rm.REMOTE_KEYS = bool(self.connected and any(self._rm_panel_fresh(P) for P in panels if P))

    def _on_tab_changed(self):
        """Ver 0.31: 팬덱 칸은 열면 저절로 목록을, 실시간 화면은 열면 켜고 떠나면 끔."""
        try:
            cur = self._notebook.tab(self._notebook.select(), 'text')
        except Exception:
            return
        if cur.startswith('팬덱') and self.connected and not getattr(self, '_fd_loaded', False) \
                and not self.busy:
            self._fd_loaded = True
            try:
                self._on_fd_refresh()
            except Exception:
                self._fd_loaded = False
        if cur == '실시간 화면':
            if self.connected and not self.preview_running and not self.busy:
                self._pv_n = 0; self._pv_t0 = None
                self._start_live_preview()
        elif self.preview_running:
            self._stop_live_preview()

    def _rm_tab_first_read(self):
        if self._rm_tab_visible() and not getattr(self, '_devmenu_auto', True) and self.connected:
            self._devmenu_auto = True
            self._devmenu_read()

    def _rm_tab_visible(self):
        try:
            return str(self._notebook.select()) == str(self._rm_tab_id)
        except Exception:
            return False

    def _remote_buttons(self, P, on):
        for b in P.get('btns', []):
            try:
                b.config(state=tk.NORMAL if on else tk.DISABLED)
            except Exception:
                pass

    def _remote_poll(self, P):
        if not P.get('alive'):
            return
        is_tab = P is getattr(self, '_rm_tab_panel', None)
        active = (not is_tab) or self._rm_tab_visible()
        if is_tab and active:
            self._rm_tab_first_read()
        if not active:
            P['last'] = 0.0
        self._rm_keys_update()
        self._remote_buttons(P, self._rm_panel_fresh(P) and self.connected and not self.busy and active)
        if active and not P['reading'] and self.connected and not self.busy:
            P['reading'] = True

            def worker():
                lcd = None
                try:
                    with rm.LOCK:
                        lcd = rm.GetLcdData()
                except Exception:
                    lcd = None
                self.after(0, lambda: self._remote_show(P, lcd))
            threading.Thread(target=worker, daemon=True).start()
        self.after(1000, lambda: self._remote_poll(P))

    def _remote_show(self, P, lcd):
        P['reading'] = False
        if not P.get('alive') or not lcd:
            return
        try:
            im = lcd_image(lcd).resize((LCD_W * 2, LCD_H * 2), Image.NEAREST)
            P['img'] = ImageTk.PhotoImage(im)
            P['canvas'].delete('all')
            P['canvas'].create_image(0, 0, anchor='nw', image=P['img'])
            P['last'] = time.time()
            alert = lcd_has_alert(lcd)
            if getattr(self, '_dev_alert', False) and not alert:
                self._set_dev_alert(False)
            P['state'].set("경고 창이 떠 있습니다. [● 가운데]를 누르면 넘어갑니다." if alert
                           else "기계 화면이 보입니다. 단추를 누르십시오.")
            self._rm_keys_update()
            self._remote_buttons(P, self.connected and not self.busy)
        except Exception:
            pass

    def _rm_after_press(self, P):
        P['last'] = 0.0
        self._rm_keys_update()

    def _remote_press(self, P, key):
        self._rm_keys_update()
        if not rm.REMOTE_KEYS or self.busy or not self._rm_panel_fresh(P):
            return
        names = {1: '가운데', 2: '위', 3: '아래', 4: '왼쪽', 5: '오른쪽', 8: '빨간 측정'}

        def worker():
            err = None
            try:
                with rm.LOCK:
                    if key == 8:
                        rm.PressRedButton()   # Ver 0.32: 누르고 있기 → 놓기
                    else:
                        rm.PressKey(key)
            except Exception as e:
                err = e
            self.after(0, lambda: (self._rm_after_press(P), P['state'].set(
                f"{names[key]} 단추를 눌렀습니다" if err is None else f"누르지 못했습니다: {err}")))
        self._remote_buttons(P, False)   # 누른 뒤 새 화면을 보고 나서 다시 누르게
        threading.Thread(target=worker, daemon=True).start()

    def _remote_measure(self, P):
        self._rm_keys_update()
        if not rm.REMOTE_KEYS or self.busy or not self._rm_panel_fresh(P):
            return

        def worker():
            err = None
            try:
                with rm.LOCK:
                    rm.TriggerMeasurement(self.aperture)
            except Exception as e:
                err = e
            self.after(0, lambda: (self._rm_after_press(P), P['state'].set(
                "옆 측정 단추를 눌렀습니다(교정 화면이면 교정을 찍습니다)" if err is None
                else f"누르지 못했습니다: {err}")))
        self._remote_buttons(P, False)
        threading.Thread(target=worker, daemon=True).start()

    def _on_alert_reboot(self):
        if self.busy:
            return
        self._set_busy(True, "기계를 다시 켜서 경고를 지우는 중입니다(10초쯤)...")
        try:
            self._alert_reboot_btn.config(state=tk.DISABLED, text="다시 켜는 중...")
        except Exception:
            pass

        def worker():
            ok = self._reboot_device()
            alert = None
            if ok:
                try:
                    time.sleep(1.0)
                    with rm.LOCK:
                        lcd = rm.GetLcdData()
                    alert = lcd_has_alert(lcd)
                except Exception:
                    alert = None

            def done():
                self._set_busy(False)
                self._hb_n = 0
                if ok and not alert:
                    self._set_dev_alert(False)
                    self._set_status("기계를 다시 켰습니다. 경고가 지워졌습니다")
                elif ok:
                    self._set_status("기계를 다시 켰지만 화면에 아직 경고가 있습니다. 기계 가운데 단추를 눌러 주십시오")
                    try:
                        self._alert_reboot_btn.config(state=tk.NORMAL, text="기계 다시 켜서 경고 지우기")
                    except Exception:
                        pass
                else:
                    self._set_status("기계를 다시 켠 뒤 연결하지 못했습니다. USB 선을 뺐다 꽂아 주십시오")
            self.after(0, done)
        threading.Thread(target=worker, daemon=True).start()

    def _show_calib(self, state, left):
        """교정 상태. 남은 값의 단위는 기계마다 달라 두 번 읽어 줄어드는 빠르기로 시간을 셈."""
        if left is not None and left >= 2 ** 31:
            left = 0          # Ver 0.38: 기한이 지난 값(음수가 큰 수로 읽힘)
        if state == 0 and left and 0 < left <= 3600:
            state = 1         # Ver 0.38: 교정 직후 상태 값이 늦게 바뀌는 동안(남은 시간은 이미 새로 생김)
        if state == 0 or left == 0:
            self._cal_lbl.config(text="교정 필요", fg='#c62828')
            self._cal_first = None
            try:
                if not self._cal_btn.winfo_ismapped():
                    self._cal_btn.pack(side=tk.LEFT, padx=(6, 0), pady=4, after=self._cal_lbl)
            except Exception:
                pass
            return
        try:
            self._cal_btn.pack_forget()
        except Exception:
            pass
        if left is None:
            self._cal_lbl.config(text="교정 됨", fg='#2e7d32')
            return
        now = time.time()
        f = self._cal_first
        if f is None or left > f[1]:
            self._cal_first = (now, left)
            f = self._cal_first
        txt = "교정 됨"
        el = now - f[0]
        d = f[1] - left
        if left < 2 ** 31:
            # Ver 0.38: 실제 기계 기록으로 남은 값 단위가 초인 것을 확인(3599 → 43초 뒤 3557)
            txt = (f"교정 됨 ({left // 60}분 남음)" if left < 7200 else f"교정 됨 (약 {left / 3600:.0f}시간 남음)")
            self._cal_lbl.config(text=txt, fg='#2e7d32' if left >= 600 else '#e65100')
            return
        if el >= 50 and d > 0:
            secs = left * el / d
            if secs >= 86400:
                txt = f"교정 됨 (만료까지 약 {secs / 86400:.0f}일)"
            elif secs >= 3600:
                txt = f"교정 됨 (만료까지 약 {secs / 3600:.0f}시간)"
            else:
                txt = f"교정 됨 (만료까지 약 {max(1, secs / 60):.0f}분)"
        self._cal_lbl.config(text=txt, fg='#2e7d32')

    def _show_device_time(self, t):
        self._time_offset = (t - dt.datetime.now()).total_seconds()
        off = abs(self._time_offset)
        self._dev_ref = (t, dt.datetime.now())
        self._paint_devtime()
        self._time_btn_state(off >= 120)
        if off >= 120 and not self._time_asked:
            self._time_asked = True
            self.after(300, lambda: self._on_sync_time(auto=True))

    def _time_btn_state(self, wrong):
        if wrong:
            self._sync_btn.config(state=tk.NORMAL, text="인터넷 표준 시각과 동기화", bg='#e65100', fg='white',
                                  activebackground='#bf4300', activeforeground='white')
        else:
            self._sync_btn.config(state=tk.DISABLED, text="맞음", bg='#dcefdc', fg='#2e7d32',
                                  disabledforeground='#2e7d32')

    @staticmethod
    def _fmt_gap(sec):
        s = int(abs(sec))
        d, s = divmod(s, 86400)
        h, s = divmod(s, 3600)
        m, s = divmod(s, 60)
        parts = []
        if d:
            parts.append(f"{d}일")
        if h:
            parts.append(f"{h}시간")
        if m and not d:
            parts.append(f"{m}분")
        if not parts:
            parts.append(f"{s}초")
        return " ".join(parts) + (" 늦음" if sec < 0 else " 빠름")

    def _on_sync_time(self, auto=False):
        if not self.connected:
            if not auto:
                messagebox.showerror("기계 시각", "기계가 연결되어 있지 않습니다")
            return
        self._sync_btn.config(state=tk.DISABLED, text="표준 시각 가져오는 중", bg='#d5dbe5', disabledforeground='#666')

        def worker():
            err = None
            dev_t = std_t = src = None
            try:
                with rm.LOCK:
                    dev_t = rm.GetTimeDT()
            except Exception as e:
                err = e
            try:
                std_t, src = rm.internet_time()
            except Exception as e:
                std_t, src = dt.datetime.now(), "PC 시계(인터넷 시각을 못 가져옴)"
            self._std_pc_mark = dt.datetime.now()
            self.after(0, lambda: self._sync_time_ask(dev_t, std_t, src, err, auto))
        threading.Thread(target=worker, daemon=True).start()

    def _sync_time_ask(self, dev_t, std_t, src, err, auto):
        self._time_btn_state(abs(self._time_offset or 0) >= 120)
        dev_s = dev_t.strftime("%Y-%m-%d %H:%M:%S") if dev_t else "읽지 못함"
        std_s = std_t.strftime("%Y-%m-%d %H:%M:%S")
        gap = ""
        if dev_t:
            g = (dev_t - std_t).total_seconds()
            gap = f"\n차이: {self._fmt_gap(g)}" if abs(g) >= 2 else "\n차이: 없음(맞음)"
        head = "기계 시각이 인터넷 표준 시각과 다릅니다.\n\n" if auto else ""
        if not messagebox.askyesno(
                "기계 시각 동기화",
                f"{head}기계 시각: {dev_s}\n표준 시각: {std_s}\n(출처: {src}){gap}\n\n"
                "기계 시각을 표준 시각과 동기화하시겠습니까?\n"
                "(기계 안 시계만 바뀌고 측정 기록·교정 자료는 그대로입니다)"):
            return
        # 사용자가 방금 [예]를 눌렀으므로 안전 층 확인 창은 한 번 건너뜀
        prev = rm.confirm
        rm.confirm = lambda t, x: True
        try:
            # 가져온 뒤 흐른 시간만큼 더해서 보냄
            now_std = std_t + (dt.datetime.now() - self._sync_pc_ref(std_t))
            ok, val = try_call(rm.SetTime, now_std.year, now_std.month, now_std.day,
                               now_std.hour, now_std.minute, now_std.second)
        finally:
            rm.confirm = prev
        if ok and val:
            self._hb_n = 0
            try:
                with rm.LOCK:
                    t = rm.GetTimeDT()
                if t:
                    self._show_device_time(t)
            except Exception:
                pass
            self._set_status(f"기계 시각을 {now_std.strftime('%Y-%m-%d %H:%M:%S')} 로 맞췄습니다")
            messagebox.showinfo("기계 시각 동기화", "기계 시각을 표준 시각으로 맞췄습니다.")
        else:
            messagebox.showerror("기계 시각 동기화", f"맞추지 못했습니다: {val}")

    def _sync_pc_ref(self, std_t):
        # 표준 시각을 받은 순간의 PC 시각(대략): 지금 PC 시각에서 PC-표준 차이를 빼지 않고,
        # 받은 직후 바로 묻기 때문에 묻는 동안 흐른 시간만 더하도록 받은 시점 PC 시각을 기록
        return getattr(self, '_std_pc_mark', dt.datetime.now())

    TAB_FONT = ('맑은 고딕', 12, 'bold')

    def _build_tab_buttons(self):
        nb = self._notebook
        self._tab_btns = []
        for i, tid in enumerate(nb.tabs()):
            text = nb.tab(tid, 'text')
            lb = tk.Label(self._tabbar, text=text, font=self.TAB_FONT, padx=16, pady=9,
                          bg='#eef1f6', fg='#333333', cursor='hand2', bd=0)
            lb.pack(side=tk.LEFT, padx=(0, 2), pady=(2, 0))
            lb.bind('<Button-1>', lambda e, t=tid: nb.select(t))
            lb.bind('<Enter>', lambda e, w=lb: self._tab_hover(w, True))
            lb.bind('<Leave>', lambda e, w=lb: self._tab_hover(w, False))
            self._tab_btns.append((tid, lb))
        nb.bind('<<NotebookTabChanged>>', lambda e: self._paint_tabs(), add='+')
        nb.bind('<<NotebookTabChanged>>', lambda e: self.after(50, self._on_tab_changed), add='+')
        self._paint_tabs()

    def _paint_tabs(self):
        try:
            cur = self._notebook.select()
        except Exception:
            return
        for tid, lb in self._tab_btns:
            if str(tid) == str(cur):
                lb.config(bg='#1e6fd9', fg='#ffffff')
            else:
                lb.config(bg='#eef1f6', fg='#333333')

    def _tab_hover(self, w, on):
        for tid, lb in self._tab_btns:
            if lb is w and str(tid) != str(self._notebook.select()):
                lb.config(bg='#cfe0f8' if on else '#eef1f6')

    # ---- Ver 0.10: 엑스라이트 서버 확인과 업데이트 ----
    def _xs_store(self):
        d = os.path.dirname(PALETTES_FILE)
        os.makedirs(d, exist_ok=True)
        return os.path.join(d, 'pantone_update.json')

    def _xs_set(self, state, text):
        self._xs_state = state
        col = {'idle': '#555', 'talk': '#1a9e00', 'ok': '#2e7d32', 'new': '#ef6c00', 'err': '#c62828'}[state]
        short = text.split(" (")[0].replace("입니다", "")
        if len(short) > 14:
            short = short[:13] + "…"
        self._xs_text.config(text="팬덱 " + short, fg=col)
        if state == 'new':
            self._xs_btn.config(state=tk.NORMAL, text=f"업데이트 ({len(self._xs_new)}개)", bg='#ef6c00',
                                activebackground='#c75a00')
        elif state == 'talk':
            self._xs_btn.config(state=tk.DISABLED, text="주고받는 중", bg='#d5dbe5')
        elif state == 'ok':
            self._xs_btn.config(state=tk.NORMAL, text="팬덱 새 판 확인", bg='#1e6fd9', activebackground='#1559b0')
        else:
            self._xs_btn.config(state=tk.NORMAL, text="팬덱 새 판 확인", bg='#1e6fd9', activebackground='#1559b0')

    def _on_xs_button(self):
        if self._xs_state == 'new':
            self._xs_update()
        else:
            self._xs_check(manual=True)

    def _xs_check(self, manual=False):
        if not self.connected:
            if manual:
                messagebox.showinfo("엑스라이트 서버", "기계를 연결해야 서버에 이 기계 번호로 물어볼 수 있습니다.")
            return
        self._xs_set('talk', "확인하는 중...")

        def worker():
            try:
                with rm.LOCK:
                    serial = rm.GetSerialNum()
                    chip = rm.GetChipId()
                    try:
                        vers = rm.ReadVersionsDotDat() or []
                    except Exception:
                        vers = []
                dev = {}
                for f in vers:
                    try:
                        dev[f[1]] = f[5]
                    except Exception:
                        pass
                sess = xs.open_session(serial, xs.chip_key(chip))
                files = xs.available_files(sess)
                self.after(0, lambda: self._xs_checked_done(files, dev, None, manual))
            except Exception as e:
                self.after(0, lambda e=e: self._xs_checked_done(None, None, e, manual))
        threading.Thread(target=worker, daemon=True).start()

    def _xs_checked_done(self, files, dev, err, manual):
        now = dt.datetime.now().strftime('%H:%M')
        if err:
            self._xs_set('err', f"연결 실패 ({now})")
            if manual:
                messagebox.showerror("엑스라이트 서버", f"서버와 통신하지 못했습니다:\n{err}")
            return
        pc = {d['sku']: d['version'] for d in pantone_decks()}
        self._xs_files = files
        new = []
        dev_new = []
        for f in files:
            if f['FileType'] != 'Fandeck' or not f['Description'].startswith('PANTONE'):
                continue
            if f['SKU'] not in pc or xs.vkey(f['VersionString']) > xs.vkey(pc[f['SKU']]):
                new.append(f)
            dv = dev.get(f['SKU'])
            if dv and xs.vkey(f['VersionString']) > xs.vkey(dv):
                dev_new.append(f)
        self._xs_new = new
        self._xs_dev_new = dev_new
        # Ver 0.44: 서버 최신 판 번호를 공용 저장소에 남겨 모바일 폰 앱의 [팬덱 새 판 확인]도 비교할 수 있게 함
        if getattr(self, '_cloud_on', False):
            latest = {'checked': dt.datetime.now().strftime('%Y-%m-%d %H:%M'), 'by': self._pc_name,
                      'decks': {f['SKU']: {'ver': f['VersionString'], 'desc': f['Description']}
                                for f in files if f.get('FileType') == 'Fandeck' and f.get('SKU')}}
            # Ver 0.52: 기계 안 판과 서버 새 판 목록도 남겨 모바일 폰 앱이 켤 때 [새 판 있음]을 보여 줌
            if dev:
                latest['dev'] = dict(dev)
                latest['newer'] = [{'sku': f['SKU'], 'desc': f['Description'], 'ver': f['VersionString'], 'dev': dev.get(f['SKU'], '')}
                                   for f in dev_new]

            def up():
                try:
                    for _ in range(3):
                        _, u = cloud.get_doc('xrite_latest')
                        if cloud.put_doc('xrite_latest', latest, u, self._pc_name):
                            break
                except Exception:
                    pass
            threading.Thread(target=up, daemon=True).start()
        if new:
            self._xs_set('new', f"새 판 {len(new)}개 있음 ({now} 확인)")
            if manual:
                messagebox.showinfo("엑스라이트 서버",
                                    "새 판 팬덱이 있습니다:\n" + "\n".join(f"{f['Description']} {f['VersionString']}" for f in new)
                                    + "\n\n[업데이트]를 누르면 이 프로그램의 팬톤 색 자료를 새 판으로 바꿉니다.")
        else:
            self._xs_set('ok', f"최신입니다 ({now} 확인)")
            if manual:
                msg = "이 프로그램의 팬톤 팬덱은 모두 최신입니다."
                if dev:
                    msg += ("\n기계 안 팬덱도 서버와 같은 판입니다." if not dev_new else
                            "\n기계 안 팬덱 중 서버에 새 판이 있는 것: " + ", ".join(f['Description'] for f in dev_new)
                            + "\n(기계에 넣는 일은 기계 쓰기라서 이 프로그램에서는 하지 않습니다)")
                messagebox.showinfo("엑스라이트 서버", msg)

    def _xs_update(self):
        files = list(self._xs_new)
        if not files:
            return
        if not messagebox.askyesno("업데이트",
                                   "엑스라이트 서버에서 새 판 팬덱을 받아 이 프로그램의 팬톤 색 자료를 바꿀까요?\n"
                                   + "\n".join(f"{f['Description']} {f['VersionString']}" for f in files)
                                   + "\n\n기계에는 아무것도 쓰지 않습니다."):
            return
        self._xs_set('talk', "받는 중...")
        store = self._xs_store()

        def worker():
            try:
                try:
                    with open(store, encoding='utf-8') as fp:
                        upd = json.load(fp)
                except Exception:
                    upd = {'decks': []}
                tmpdir = os.path.dirname(store)
                for i, f in enumerate(files):
                    path = os.path.join(tmpdir, f"_{f['SKU']}.fdk")
                    self.after(0, lambda i=i, f=f: self._xs_set('talk', f"받는 중 {i + 1}/{len(files)} {f['Description']}"))
                    xs.download(f['FileURL'], path)
                    cols = xs.parse_fdk(path)
                    try:
                        os.remove(path)
                    except Exception:
                        pass
                    if not cols:
                        raise Exception(f"{f['Description']} 파일에서 색을 읽지 못했습니다")
                    ko = next((d['ko'] for d in pantone_decks() if d['sku'] == f['SKU']), f['Description'])
                    upd['decks'] = [d for d in upd['decks'] if d['sku'] != f['SKU']] + [{
                        'sku': f['SKU'], 'name': f['Description'], 'ko': ko, 'version': f['VersionString'],
                        'date': f['VersionDate'].split()[0], 'edited': '', 'colors': cols}]
                with open(store + '.tmp', 'w', encoding='utf-8') as fp:
                    json.dump(upd, fp, ensure_ascii=False, separators=(',', ':'))
                os.replace(store + '.tmp', store)
                self.after(0, lambda: self._xs_update_done(files, None))
            except Exception as e:
                self.after(0, lambda e=e: self._xs_update_done(files, e))
        threading.Thread(target=worker, daemon=True).start()

    def _xs_update_done(self, files, err):
        global _PANTONE
        if err:
            self._xs_set('err', "업데이트 실패")
            messagebox.showerror("업데이트", f"업데이트하지 못했습니다:\n{err}")
            return
        _PANTONE = None
        try:
            self._pt_fill()
            self.compare_palette_combo['values'] = self._palette_names_for_compare()
        except Exception:
            pass
        self._xs_new = []
        self._xs_set('ok', "업데이트됐습니다 (최신)")
        messagebox.showinfo("업데이트", "업데이트됐습니다.\n" + "\n".join(
            f"{f['Description']} → {f['VersionString']}" for f in files))

    def _build_status_bar(self):
        self.status_var = tk.StringVar(value="준비 중...")
        status_bar = ttk.Label(self, textvariable=self.status_var,
                               relief=tk.SUNKEN, anchor=tk.W, padding=(6, 3))
        status_bar.pack(fill=tk.X, side=tk.BOTTOM)

    def _set_status(self, text):
        self.status_var.set(text)

    def _set_busy(self, busy, text=None):
        self.busy = busy
        state = tk.DISABLED if busy else tk.NORMAL
        for side in ('ref', 'smp'):
            try:
                self.widgets[side]['measure_btn'].config(state=state)
            except Exception:
                pass
        if text:
            self._set_status(text)

    def _update_status_bar(self, extra=None):
        parts = []
        parts.append("연결됨." if self.connected else "연결 안 됨.")
        if self.device_info.get('fw'):
            parts.append(f"FW: {self.device_info['fw']}")
        if self.device_info.get('sn'):
            parts.append(f"SN: {self.device_info['sn']}")
        if self.device_info.get('count') is not None:
            parts.append(f"기록 수: {self.device_info['count']}")
        if self.device_info.get('dev_time'):
            parts.append(f"기계 시각: {self.device_info['dev_time']}")
        if extra:
            parts.append(extra)
        self._set_status("  ".join(parts))

    # ======================================================================
    #  ВКЛАДКА 1. ИЗМЕРЕНИЯ
    # ======================================================================

    def _tab_measurement(self, nb):
        frame = ttk.Frame(nb, padding=8)
        nb.add(frame, text="컬러 찾기·비교")

        top = ttk.Frame(frame)
        top.pack(fill=tk.BOTH, expand=True)

        self._build_panel(top, 'ref').pack(side=tk.LEFT, fill=tk.BOTH,
                                           expand=True, padx=(0, 5))
        self._build_panel(top, 'smp').pack(side=tk.LEFT, fill=tk.BOTH,
                                           expand=True, padx=(5, 0))

        # ---- 비교 방식 ----
        cmp_frame = ttk.LabelFrame(frame, text="비교 방식")
        cmp_frame.pack(fill=tk.X, pady=(10, 0))

        row1 = ttk.Frame(cmp_frame)
        row1.pack(fill=tk.X, padx=4, pady=4)

        ttk.Label(row1, text="팔레트:").pack(side=tk.LEFT, padx=4)
        self.compare_palette_var = tk.StringVar(value=PSEUDO_CMYK)
        self.compare_palette_combo = ttk.Combobox(
            row1, textvariable=self.compare_palette_var,
            values=self._palette_names_for_compare(),
            width=28, state='readonly')
        self.compare_palette_combo.pack(side=tk.LEFT, padx=4)
        self.compare_palette_combo.bind(
            '<<ComboboxSelected>>', lambda e: self._on_palette_changed())

        ttk.Label(row1, text="섞을 색 수(N):").pack(side=tk.LEFT, padx=(16, 4))
        self.n_mix_var = tk.StringVar(value="3")
        self.n_mix_spin = ttk.Spinbox(row1, from_=1, to=20, width=5,
                                      textvariable=self.n_mix_var)
        self.n_mix_spin.pack(side=tk.LEFT, padx=4)

        # ---- Источник эталона ----
        row2 = ttk.Frame(cmp_frame)
        row2.pack(fill=tk.X, padx=4, pady=4)

        ttk.Label(row2, text="기준색:").pack(side=tk.LEFT, padx=4)
        self.ref_source_var = tk.StringVar(value='measure')
        ttk.Radiobutton(row2, text="측정값으로", value='measure',
                        variable=self.ref_source_var,
                        command=self._on_ref_source_changed).pack(side=tk.LEFT, padx=4)
        ttk.Radiobutton(row2, text="CMYK 직접 입력", value='cmyk',
                        variable=self.ref_source_var,
                        command=self._on_ref_source_changed).pack(side=tk.LEFT, padx=4)
        ttk.Radiobutton(row2, text="RGB 직접 입력", value='rgb',
                        variable=self.ref_source_var,
                        command=self._on_ref_source_changed).pack(side=tk.LEFT, padx=4)

        # ---- Поля ручного CMYK ----
        self.manual_cmyk_frame = ttk.Frame(cmp_frame)
        self.manual_cmyk_frame.pack(fill=tk.X, padx=4, pady=2)
        self.man_c_var = tk.StringVar(value="0")
        self.man_m_var = tk.StringVar(value="0")
        self.man_y_var = tk.StringVar(value="0")
        self.man_k_var = tk.StringVar(value="0")
        for label, var in (("C %", self.man_c_var), ("M %", self.man_m_var),
                           ("Y %", self.man_y_var), ("K %", self.man_k_var)):
            ttk.Label(self.manual_cmyk_frame, text=label).pack(side=tk.LEFT, padx=(4, 0))
            ttk.Entry(self.manual_cmyk_frame, textvariable=var, width=7).pack(
                side=tk.LEFT, padx=2)

        # ---- Поля ручного RGB ----
        self.manual_rgb_frame = ttk.Frame(cmp_frame)
        self.manual_rgb_frame.pack(fill=tk.X, padx=4, pady=2)
        self.man_r_var = tk.StringVar(value="128")
        self.man_g_var = tk.StringVar(value="128")
        self.man_b_var = tk.StringVar(value="128")
        for label, var in (("R", self.man_r_var), ("G", self.man_g_var),
                           ("B", self.man_b_var)):
            ttk.Label(self.manual_rgb_frame, text=label).pack(side=tk.LEFT, padx=(4, 0))
            ttk.Entry(self.manual_rgb_frame, textvariable=var, width=5).pack(
                side=tk.LEFT, padx=2)

        # ---- Кнопки ----
        actions = ttk.Frame(frame)
        actions.pack(fill=tk.X, pady=(8, 0))

        ttk.Button(actions, text="계산하기",
                   command=self._on_calculate).pack(side=tk.LEFT)
        ttk.Button(actions, text="기계에서 최근 2개 가져오기(양쪽)",
                   command=self._on_import_both).pack(side=tk.LEFT, padx=5)
        ttk.Button(actions, text="RM200 다시 연결",
                   command=self._connect_async).pack(side=tk.LEFT, padx=5)

        res_frame = ttk.LabelFrame(frame, text="결과")
        res_frame.pack(fill=tk.BOTH, expand=False, pady=(8, 0))
        self.result_text = tk.Text(res_frame, height=12, wrap=tk.NONE,
                                   font=("Consolas", 10))
        self.result_text.pack(fill=tk.BOTH, expand=True, padx=5, pady=5)

        self._on_ref_source_changed()
        self._on_palette_changed()

    def _on_ref_source_changed(self):
        src = self.ref_source_var.get()
        # Скрываем всё
        self.manual_cmyk_frame.pack_forget()
        self.manual_rgb_frame.pack_forget()
        if src == 'cmyk':
            self.manual_cmyk_frame.pack(fill=tk.X, padx=4, pady=2)
        elif src == 'rgb':
            self.manual_rgb_frame.pack(fill=tk.X, padx=4, pady=2)

    def _on_palette_changed(self):
        pal = self.compare_palette_var.get()
        if pal == PSEUDO_CMYK:
            self.n_mix_spin.config(state=tk.DISABLED)
        else:
            self.n_mix_spin.config(state=tk.NORMAL)

    def _build_panel(self, parent, side):
        data = self.state_data[side]
        w = self.widgets[side]

        frame = ttk.LabelFrame(parent, text=data['title'], padding=10)

        # Ver 0.15: 색 칸을 크게(칸 너비 가득, 높이 220). 창 크기에 맞춰 다시 그림
        w['swatch'] = tk.Canvas(frame, width=300, height=220, bg='white',
                                highlightthickness=1,
                                highlightbackground='#888')
        w['swatch'].pack(fill=tk.X)
        w['swatch'].create_text(150, 110, text="자료 없음", fill="#888")
        w['swatch'].bind('<Configure>', lambda e, s=side: self._update_panel(s))

        w['lab_var'] = tk.StringVar(value="—")
        ttk.Label(frame, textvariable=w['lab_var'],
                  font=("Consolas", 11)).pack(pady=(6, 2))

        # Ver 0.13: 잰 색(평균)과 가장 가까운 팬톤을 바로 보여 줌. 누르면 팬톤 색 보기로 감
        ptr = tk.Frame(frame, bg='#eef4ff', cursor='hand2', highlightthickness=1,
                       highlightbackground='#9bbcf0')
        ptr.pack(fill=tk.X, pady=(2, 4))
        w['pt_chip'] = tk.Canvas(ptr, width=132, height=52, bg='#eef4ff', highlightthickness=0,
                                 cursor='hand2')
        w['pt_chip'].pack(side=tk.LEFT, padx=(4, 6), pady=3)
        w['pt_var'] = tk.StringVar(value="가장 가까운 팬톤: 측정하면 여기에 나옵니다")
        lb = tk.Label(ptr, textvariable=w['pt_var'], bg='#eef4ff', fg='#1e3a5f', anchor='w',
                      justify=tk.LEFT, font=('맑은 고딕', 10, 'bold'), cursor='hand2')
        lb.pack(side=tk.LEFT, fill=tk.X, expand=True)
        for wd in (ptr, w['pt_chip'], lb):
            wd.bind('<Button-1>', lambda e, s=side: self._goto_pantone(s))
        # Ver 0.53: 찾을 팬톤 견본책 고르기(1·2·3순위를 이 견본책에서 매김, 기억함)
        dkr = tk.Frame(frame)
        dkr.pack(fill=tk.X, pady=(0, 4))
        tk.Label(dkr, text="찾을 견본책:", font=('맑은 고딕', 9)).pack(side=tk.LEFT)
        if not hasattr(self, '_deck_var'):
            self._deck_var = tk.StringVar(value=self._deck_load())
        cb = ttk.Combobox(dkr, textvariable=self._deck_var, state='readonly', width=34,
                          values=self._deck_values())
        cb.pack(side=tk.LEFT, padx=4)
        mv = tk.StringVar(value=f"재질: {getattr(self, '_mat_name', '') or '고르지 않음'}")
        self._mat_vars = getattr(self, '_mat_vars', []) + [mv]
        ttk.Button(dkr, textvariable=mv, command=lambda: self._mat_window()).pack(side=tk.LEFT, padx=4)
        cb.bind('<<ComboboxSelected>>', lambda e: self._deck_changed())
        w['deck_cb'] = cb
        # Ver 0.93: 조광페인트 CKB Ver.2 칩 쌓기
        tk.Button(dkr, text="조광 CKB 칩으로 넣기", command=lambda s=side: self._ckb_add_side(s), relief=tk.FLAT, padx=8,
                  font=('맑은 고딕', 9, 'bold'), bg='#c62828', fg='white', cursor='hand2').pack(side=tk.LEFT, padx=4)

        list_frame = ttk.LabelFrame(frame, text="측정값 목록", padding=4)
        list_frame.pack(fill=tk.BOTH, expand=True, pady=5)
        w['listbox'] = tk.Text(list_frame, height=4, width=40,
                               font=("Consolas", 9), state=tk.DISABLED)
        w['listbox'].pack(fill=tk.BOTH, expand=True)

        btns = ttk.Frame(frame)
        btns.pack(fill=tk.X, pady=(5, 0))
        w['measure_btn'] = ttk.Button(btns, text="측정",
                                      command=lambda: self._on_measure(side))
        w['measure_btn'].pack(side=tk.LEFT, padx=(0, 3))
        ttk.Button(btns, text="가져오기",
                   command=lambda: self._on_import_latest(side)).pack(side=tk.LEFT, padx=3)
        ttk.Button(btns, text="지우기",
                   command=lambda: self._on_clear(side)).pack(side=tk.LEFT, padx=3)
        tk.Button(btns, text="우리 물건에서 찾기", command=lambda: self._find_own(side),
                  relief=tk.FLAT, padx=10, font=('맑은 고딕', 10, 'bold'), cursor='hand2',
                  bg='#2e7d32', fg='white', activebackground='#1b5e20',
                  activeforeground='white').pack(side=tk.RIGHT, padx=3)
        tk.Button(btns, text="팬톤에서 찾기", command=lambda: self._goto_pantone(side),
                  relief=tk.FLAT, padx=10, font=('맑은 고딕', 10, 'bold'), cursor='hand2',
                  bg='#1e6fd9', fg='white', activebackground='#1559b0',
                  activeforeground='white').pack(side=tk.LEFT, padx=3)

        return frame

    # ======================================================================
    #  ВКЛАДКА 2. ПАЛИТРЫ
    # ======================================================================

    def _tab_palettes(self, nb):
        frame = ttk.Frame(nb, padding=10)
        nb.add(frame, text="내 팔레트")

        # --- Верхняя панель: выбор палитры + операции ---
        top = ttk.Frame(frame)
        top.pack(fill=tk.X, pady=(0, 6))

        ttk.Label(top, text="팔레트:").pack(side=tk.LEFT, padx=4)
        self.palettes_tab_selector_var = tk.StringVar()
        self.palettes_tab_selector = ttk.Combobox(
            top, textvariable=self.palettes_tab_selector_var,
            values=list(self.palettes.keys()), width=30, state='readonly')
        self.palettes_tab_selector.pack(side=tk.LEFT, padx=4)
        self.palettes_tab_selector.bind(
            '<<ComboboxSelected>>', lambda e: self._refresh_palette_entries())

        ttk.Button(top, text="팔레트 추가",
                   command=self._on_palette_add).pack(side=tk.LEFT, padx=4)
        ttk.Button(top, text="자식 폴더 추가",
                   command=self._on_palette_add_child).pack(side=tk.LEFT, padx=4)
        ttk.Button(top, text="이름 바꾸기",
                   command=self._on_palette_rename).pack(side=tk.LEFT, padx=4)
        ttk.Button(top, text="지우기",
                   command=self._on_palette_delete).pack(side=tk.LEFT, padx=4)

        # --- Список цветов (Treeview) ---
        mid = ttk.Frame(frame)
        mid.pack(fill=tk.BOTH, expand=True)
        # Ver 0.20: 왼쪽 폴더 나무 ("LVT/시리즈A" → LVT 아래 시리즈A)
        ff = ttk.Frame(mid)
        ff.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 8))
        ttk.Label(ff, text="폴더", font=('맑은 고딕', 10, 'bold')).pack(anchor='w')
        self.pal_folder_tree = ttk.Treeview(ff, show='tree', selectmode='browse', height=18)
        self.pal_folder_tree.column('#0', width=220)
        self.pal_folder_tree.pack(fill=tk.Y, expand=True)
        self.pal_folder_tree.bind('<<TreeviewSelect>>', self._on_pal_folder_select)
        self._hold_bind(self.pal_folder_tree)
        tree_frame = ttk.Frame(mid)
        tree_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        columns = ('sw', 'name', 'L', 'a', 'b')
        self.palette_tree = ttk.Treeview(tree_frame, columns=columns,
                                         show='headings', selectmode='extended')
        self.palette_tree.heading('sw', text='색')
        self.palette_tree.column('sw', width=60, anchor='center')
        self.palette_tree.heading('name', text='이름')
        self.palette_tree.heading('L', text='L*')
        self.palette_tree.heading('a', text='a*')
        self.palette_tree.heading('b', text='b*')
        self.palette_tree.column('name', width=260, anchor='w')
        self.palette_tree.column('L', width=90, anchor='e')
        self.palette_tree.column('a', width=90, anchor='e')
        self.palette_tree.column('b', width=90, anchor='e')

        scrollbar = ttk.Scrollbar(tree_frame, orient=tk.VERTICAL,
                                  command=self.palette_tree.yview)
        self.palette_tree.configure(yscrollcommand=scrollbar.set)
        self.palette_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        # --- Нижняя панель: операции с цветами ---
        bottom = ttk.Frame(frame)
        bottom.pack(fill=tk.X, pady=(6, 0))

        ttk.Button(bottom, text="새 색 측정해 넣기",
                   command=self._on_palette_measure).pack(side=tk.LEFT, padx=3)
        ttk.Button(bottom, text="직접 입력",
                   command=self._on_palette_manual).pack(side=tk.LEFT, padx=3)
        ttk.Button(bottom, text="색 이름 바꾸기",
                   command=self._on_palette_entry_rename).pack(side=tk.LEFT, padx=3)
        ttk.Button(bottom, text="색 지우기",
                   command=self._on_palette_entry_delete).pack(side=tk.LEFT, padx=3)
        ttk.Button(bottom, text="색 복사",
                   command=self._on_palette_entry_dup).pack(side=tk.LEFT, padx=3)
        ttk.Button(bottom, text="출장에서 잰 색 한꺼번에 불러오기",
                   command=lambda: self._bulk_import()).pack(side=tk.LEFT, padx=(14, 3))

        self.palettes_status = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.palettes_status,
                  padding=(0, 6, 0, 0), foreground="#555").pack(anchor=tk.W)

        # Инициализация
        if self.palettes:
            first = sorted(self.palettes.keys())[0]
            self.palettes_tab_selector_var.set(first)
        self._refresh_palette_entries()
        self._refresh_pal_folders()

    def _refresh_palette_list(self):
        # обновляем оба комбобокса
        try:
            self.palettes_tab_selector['values'] = sorted(self.palettes.keys())
        except Exception:
            pass
        self._refresh_pal_folders()
        try:
            self.compare_palette_combo['values'] = self._palette_names_for_compare()
        except Exception:
            pass

    # ---- Ver 0.20: 폴더 나무 ----
    @staticmethod
    def _pal_folders(names):
        """'LVT/시리즈A' 같은 이름에서 모든 폴더 경로(중간 폴더 포함)를 정렬해서."""
        out = set()
        for n in names:
            parts = [x for x in n.split('/')]
            for i in range(1, len(parts) + 1):
                out.add('/'.join(parts[:i]))
        return sorted(out)

    def _refresh_pal_folders(self):
        t = getattr(self, 'pal_folder_tree', None)
        if t is None:
            return
        cur = self._current_palette_name()
        t.delete(*t.get_children())
        for path in self._pal_folders(self.palettes.keys()):
            parent = path.rsplit('/', 1)[0] if '/' in path else ''
            label = path.rsplit('/', 1)[-1]
            n = len(self.palettes[path]['entries']) if path in self.palettes else 0
            t.insert(parent, 'end', iid=path, text=f"{label}  ({n})", open=True)
        if cur and t.exists(cur):
            t.selection_set(cur)
            t.see(cur)

    def _on_pal_folder_select(self, e=None):
        sel = self.pal_folder_tree.selection()
        if not sel:
            return
        name = sel[0]
        if name not in self.palettes:
            # 이름만 있는 중간 폴더 → 빈 팔레트로 만들어 둠
            self.palettes[name] = {'entries': []}
            self._save_palettes()
        if self.palettes_tab_selector_var.get() != name:
            self.palettes_tab_selector_var.set(name)
            self._refresh_palette_entries()

    def _on_palette_add_child(self):
        cur = self._current_palette_name()
        if not cur:
            messagebox.showinfo("자식 폴더", "먼저 왼쪽에서 부모 폴더(팔레트)를 고르십시오.")
            return
        name = simpledialog.askstring("자식 폴더 추가", f"'{cur}' 아래에 만들 폴더 이름:", parent=self)
        if not name or not name.strip():
            return
        full = cur + '/' + name.strip().strip('/')
        if full in self.palettes:
            messagebox.showwarning("내 팔레트", "같은 이름의 폴더가 이미 있습니다.")
            return
        self.palettes[full] = {'entries': []}
        self._save_palettes()
        self.palettes_tab_selector_var.set(full)
        self._refresh_palette_list()
        self._refresh_palette_entries()

    def _current_palette_name(self):
        return self.palettes_tab_selector_var.get()

    def _current_palette(self):
        n = self._current_palette_name()
        return self.palettes.get(n)

    def _refresh_palette_entries(self):
        for item in self.palette_tree.get_children():
            self.palette_tree.delete(item)

        p = self._current_palette()
        if not p:
            self.palettes_status.set("팔레트를 고르지 않았습니다.")
            return

        for i, e in enumerate(p['entries']):
            L, a, b = e['lab']
            rgb = '#%02x%02x%02x' % lab_to_rgb(L, a, b)
            tag = 'c' + rgb[1:]
            try:
                self.palette_tree.tag_configure(tag, background=rgb,
                                                foreground='#000' if L > 55 else '#fff')
            except Exception:
                pass
            self.palette_tree.insert('', 'end', iid=str(i), tags=(tag,),
                                     values=('', e['name'],
                                             f"{L:.3f}", f"{a:.3f}", f"{b:.3f}"))
        self.palettes_status.set(f"팔레트 색 수: {len(p['entries'])}")
        try:
            t = self.pal_folder_tree
            cur = self._current_palette_name()
            if t.exists(cur):
                t.item(cur, text=f"{cur.rsplit('/', 1)[-1]}  ({len(p['entries'])})")
        except Exception:
            pass

    def _selected_palette_indices(self):
        sel = self.palette_tree.selection()
        return [int(i) for i in sel]

    # --- операции с палитрами ---

    def _on_palette_add(self):
        name = simpledialog.askstring("새 팔레트",
                                      "팔레트 이름:",
                                      parent=self)
        if not name:
            return
        name = name.strip()
        if not name:
            return
        if name in self.palettes:
            messagebox.showwarning("내 팔레트", "같은 이름의 팔레트가 이미 있습니다.")
            return
        self.palettes[name] = {'entries': []}
        self._save_palettes()
        self._refresh_palette_list()
        self.palettes_tab_selector_var.set(name)
        self._refresh_palette_entries()

    def _on_palette_rename(self):
        old = self._current_palette_name()
        if old not in self.palettes:
            return
        new = simpledialog.askstring("팔레트 이름 바꾸기",
                                     "새 이름:",
                                     initialvalue=old, parent=self)
        if not new:
            return
        new = new.strip()
        if not new or new == old:
            return
        if new in self.palettes:
            messagebox.showwarning("내 팔레트", "같은 이름의 팔레트가 이미 있습니다.")
            return
        # сохраняем порядок
        items = list(self.palettes.items())
        self.palettes = {}
        for k, v in items:
            if k == old:
                k = new
            elif k.startswith(old + '/'):
                k = new + k[len(old):]   # Ver 0.20: 자식 폴더도 함께
            self.palettes[k] = v
        self._save_palettes()
        self._refresh_palette_list()
        self.palettes_tab_selector_var.set(new)
        self._refresh_palette_entries()

    def _on_palette_delete(self):
        name = self._current_palette_name()
        if name not in self.palettes:
            return
        if not messagebox.askyesno("팔레트 지우기",
                                   f"팔레트 '{name}' 을(를) 지울까요? "
                                   f"({len(self.palettes[name]['entries'])} 개 색)?"):
            return
        del self.palettes[name]
        self._save_palettes()
        self._refresh_palette_list()
        if self.palettes:
            self.palettes_tab_selector_var.set(list(self.palettes.keys())[0])
        else:
            self.palettes_tab_selector_var.set('')
        self._refresh_palette_entries()

    # --- операции с цветами палитры ---

    def _auto_entry_name(self, p):
        used = {e['name'] for e in p['entries']}
        i = 1
        while True:
            n = f"Color {i}"
            if n not in used:
                return n
            i += 1

    def _add_entry_to_current_palette(self, lab, name=None):
        p = self._current_palette()
        if not p:
            messagebox.showwarning("내 팔레트",
                                   "먼저 팔레트를 만들거나 고르십시오.")
            return
        if name is None:
            name = self._auto_entry_name(p)
        p['entries'].append({'name': name, 'lab': tuple(lab)})
        self._save_palettes()
        self._refresh_palette_entries()

    def _on_palette_measure(self):
        if not self.connected:
            messagebox.showerror("오류", "RM200 과 연결되어 있지 않습니다")
            return
        if self.busy:
            return
        if self._current_palette() is None:
            messagebox.showwarning("내 팔레트",
                                   "먼저 팔레트를 만들거나 고르십시오.")
            return

        self._set_busy(True, "측정 중입니다... RM200 을 측정할 곳에 대고 기다리십시오.")

        def worker():
            try:
                prev_count = safe_command(rm.GetNumberOfEntries) or 0
                safe_command(rm.TriggerMeasurement, self.aperture)

                deadline = time.time() + self.timeout
                got = False
                time.sleep(2.5)   # Ver 0.33: 기계가 재는 동안은 묻지 않음(바쁜 기계에 물으면 USB 시간 초과)
                while time.time() < deadline:
                    try:
                        cnt = safe_command(rm.GetNumberOfEntries)
                    except Exception:
                        cnt = None
                    if cnt is not None and cnt > prev_count:
                        got = True
                        break
                    time.sleep(POLL_INTERVAL)

                if not got:
                    raise TimeoutError("정해진 시간 안에 측정이 끝나지 않았습니다")

                time.sleep(POST_MEAS_PAUSE)

                if self.reconnect_after:
                    self._reconnect_device()

                data = safe_command(rm.FetchFile, "MeasDataV05.dat")
                records = parse_measdata(data)
                if not records:
                    raise RuntimeError("기록 파일에 쓸 수 있는 측정값이 없습니다")

                self.after(0, lambda: self._on_palette_pick_records(records, None))
            except Exception as e:
                self.after(0, lambda e=e: self._on_palette_pick_records(None, e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_palette_pick_records(self, records, error):
        self._set_busy(False)
        if error:
            self._set_status(f"측정 오류: {error}")
            messagebox.showerror("측정 오류", str(error))
            return
        chosen = self._show_pick_record_dialog('ref', records)
        if chosen is None:
            self._set_status("팔레트에 넣지 않았습니다")
            return
        self._add_entry_to_current_palette(chosen['sample_lab'])
        self._set_status("팔레트에 색을 넣었습니다")

    def _on_palette_manual(self):
        if self._current_palette() is None:
            messagebox.showwarning("내 팔레트",
                                   "먼저 팔레트를 만들거나 고르십시오.")
            return
        lab = self._ask_manual_color("팔레트에 넣을 새 색")
        if lab is None:
            return
        self._add_entry_to_current_palette(lab)

    def _on_palette_entry_rename(self):
        idxs = self._selected_palette_indices()
        if not idxs:
            return
        p = self._current_palette()
        if not p:
            return
        i = idxs[0]
        if i < 0 or i >= len(p['entries']):
            return
        old = p['entries'][i]['name']
        new = simpledialog.askstring("색 이름 바꾸기",
                                     "새 이름:",
                                     initialvalue=old, parent=self)
        if not new:
            return
        new = new.strip()
        if not new:
            return
        p['entries'][i]['name'] = new
        self._save_palettes()
        self._refresh_palette_entries()

    def _on_palette_entry_dup(self):
        idxs = self._selected_palette_indices()
        if not idxs:
            return
        p = self._current_palette()
        if not p:
            return
        i = idxs[0]
        if i < 0 or i >= len(p['entries']):
            return
        src = p['entries'][i]
        dup = {'name': self._auto_entry_name(p), 'lab': tuple(src['lab'])}
        p['entries'].append(dup)
        self._save_palettes()
        self._refresh_palette_entries()

    def _on_palette_entry_delete(self):
        idxs = sorted(self._selected_palette_indices(), reverse=True)
        if not idxs:
            return
        p = self._current_palette()
        if not p:
            return
        if not messagebox.askyesno("지우기",
                                   f"색 {len(idxs)}개를 지울까요?"):
            return
        for i in idxs:
            if 0 <= i < len(p['entries']):
                del p['entries'][i]
        self._save_palettes()
        self._refresh_palette_entries()

    # --- импорт/экспорт ---

    def _on_palette_export(self):
        name = self._current_palette_name()
        if name not in self.palettes:
            return
        target = filedialog.asksaveasfilename(
            title="팔레트 내보내기",
            initialfile=f"{name}.json",
            defaultextension=".json",
            filetypes=[("JSON", "*.json")])
        if not target:
            return
        try:
            data = {
                'name': name,
                'entries': [
                    {'name': e['name'], 'lab': list(e['lab'])}
                    for e in self.palettes[name]['entries']
                ],
            }
            with open(target, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            self.palettes_status.set(f"{target} 로 내보냈습니다")
        except Exception as e:
            messagebox.showerror("오류", str(e))

    def _on_palette_import(self):
        src = filedialog.askopenfilename(
            title="팔레트 가져오기",
            filetypes=[("JSON", "*.json"), ("모든 파일", "*.*")])
        if not src:
            return
        try:
            with open(src, 'r', encoding='utf-8') as f:
                data = json.load(f)
            name = data.get('name') or os.path.splitext(os.path.basename(src))[0]
            entries = data.get('entries', [])
            if name in self.palettes:
                if not messagebox.askyesno(
                        "가져오기",
                        f"팔레트 '{name}' 이(가) 이미 있습니다. 덮어쓸까요?"):
                    return
            self.palettes[name] = {'entries': [
                {'name': e.get('name', 'Color'),
                 'lab': (float(e['lab'][0]), float(e['lab'][1]), float(e['lab'][2]))}
                for e in entries if 'lab' in e
            ]}
            self._save_palettes()
            self._refresh_palette_list()
            self.palettes_tab_selector_var.set(name)
            self._refresh_palette_entries()
            self.palettes_status.set(f"가져왔습니다: {name}")
        except Exception as e:
            messagebox.showerror("오류", str(e))

    def _on_palette_export_all(self):
        target = filedialog.asksaveasfilename(
            title="팔레트 모두 내보내기",
            initialfile="palettes.json",
            defaultextension=".json",
            filetypes=[("JSON", "*.json")])
        if not target:
            return
        try:
            data = {'palettes': [
                {
                    'name': n,
                    'entries': [
                        {'name': e['name'], 'lab': list(e['lab'])}
                        for e in p['entries']
                    ],
                }
                for n, p in self.palettes.items()
            ]}
            with open(target, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            self._set_status(f"{target} 로 내보냈습니다")
        except Exception as e:
            messagebox.showerror("오류", str(e))

    def _on_palette_import_all(self):
        src = filedialog.askopenfilename(
            title="팔레트 가져오기",
            filetypes=[("JSON", "*.json"), ("모든 파일", "*.*")])
        if not src:
            return
        try:
            with open(src, 'r', encoding='utf-8') as f:
                data = json.load(f)
            count = 0
            for p in data.get('palettes', []):
                name = p.get('name', 'Unnamed')
                self.palettes[name] = {'entries': [
                    {'name': e.get('name', 'Color'),
                     'lab': (float(e['lab'][0]), float(e['lab'][1]), float(e['lab'][2]))}
                    for e in p.get('entries', []) if 'lab' in e
                ]}
                count += 1
            self._save_palettes()
            self._refresh_palette_list()
            self._set_status(f"팔레트 {count}개를 가져왔습니다")
        except Exception as e:
            messagebox.showerror("오류", str(e))

    # --- Диалог ручного ввода цвета ---

    def _ask_manual_color(self, title="색 입력", initial=None):
        """
        Lab 값 또는 None 을 돌려준다.
        """
        dlg = tk.Toplevel(self)
        dlg.title(title)
        dlg.transient(self)
        dlg.grab_set()
        dlg.geometry("380x220")

        mode_var = tk.StringVar(value='cmyk')

        ttk.Radiobutton(dlg, text="CMYK", value='cmyk',
                        variable=mode_var).grid(row=0, column=0, padx=8, pady=8, sticky='w')
        ttk.Radiobutton(dlg, text="RGB", value='rgb',
                        variable=mode_var).grid(row=0, column=1, padx=8, pady=8, sticky='w')

        c_var = tk.StringVar(value="0")
        m_var = tk.StringVar(value="0")
        y_var = tk.StringVar(value="0")
        k_var = tk.StringVar(value="0")
        r_var = tk.StringVar(value="128")
        g_var = tk.StringVar(value="128")
        b_var = tk.StringVar(value="128")

        def build_fields():
            for w in dlg.grid_slaves():
                info = w.grid_info()
                if int(info.get('row', -1)) >= 1:
                    w.grid_forget()

            if mode_var.get() == 'cmyk':
                for i, (label, var) in enumerate(
                        (("C %", c_var), ("M %", m_var),
                         ("Y %", y_var), ("K %", k_var))):
                    ttk.Label(dlg, text=label).grid(row=1, column=i*2, padx=4,
                                                    pady=8, sticky='e')
                    ttk.Entry(dlg, textvariable=var, width=8).grid(
                        row=1, column=i*2+1, padx=4, pady=8)
            else:
                for i, (label, var) in enumerate(
                        (("R", r_var), ("G", g_var), ("B", b_var))):
                    ttk.Label(dlg, text=label).grid(row=1, column=i*2, padx=4,
                                                    pady=8, sticky='e')
                    ttk.Entry(dlg, textvariable=var, width=8).grid(
                        row=1, column=i*2+1, padx=4, pady=8)

        mode_var.trace_add('write', lambda *a: build_fields())
        build_fields()

        result = {'lab': None}

        def on_ok():
            try:
                if mode_var.get() == 'cmyk':
                    c = float(c_var.get())
                    m = float(m_var.get())
                    y = float(y_var.get())
                    k = float(k_var.get())
                    result['lab'] = cmyk_to_lab(c, m, y, k)
                else:
                    r = int(r_var.get())
                    g = int(g_var.get())
                    b = int(b_var.get())
                    result['lab'] = srgb_to_lab(r, g, b)
            except Exception as e:
                messagebox.showerror("오류", f"값이 잘못됐습니다: {e}",
                                     parent=dlg)
                return
            dlg.destroy()

        def on_cancel():
            dlg.destroy()

        btns = ttk.Frame(dlg)
        btns.grid(row=3, column=0, columnspan=8, pady=10)
        ttk.Button(btns, text="OK", command=on_ok).pack(side=tk.LEFT, padx=6)
        ttk.Button(btns, text="취소", command=on_cancel).pack(side=tk.LEFT, padx=6)

        self.wait_window(dlg)
        return result['lab']

    # ======================================================================
    #  ВКЛАДКА 3. УСТРОЙСТВО
    # ======================================================================

    def _tab_device(self, nb):
        frame = ttk.Frame(nb, padding=10)
        nb.add(frame, text="기계 정보")

        info = ttk.LabelFrame(frame, text="정보")
        info.pack(fill=tk.X, pady=(0, 8))

        self.dev_text = tk.Text(info, height=12, font=("Consolas", 10),
                                state=tk.DISABLED, wrap=tk.NONE)
        self.dev_text.pack(fill=tk.X, padx=4, pady=4)

        row = ttk.Frame(info)
        row.pack(fill=tk.X, padx=4, pady=(0, 4))
        ttk.Button(row, text="모두 읽기",
                   command=self._on_device_read_all).pack(side=tk.LEFT, padx=2)
        ttk.Button(row, text="배터리",
                   command=self._on_device_battery).pack(side=tk.LEFT, padx=2)
        ttk.Button(row, text="온도",
                   command=self._menu_temperature).pack(side=tk.LEFT, padx=2)
        ttk.Button(row, text="ΔE 설정값",
                   command=self._on_device_deltae).pack(side=tk.LEFT, padx=2)

        mode = ttk.LabelFrame(frame, text="기계 동작 모드(보기만)")
        mode.pack(fill=tk.X, pady=(0, 8))
        self.mode_var = tk.StringVar(value="?")
        ttk.Entry(mode, textvariable=self.mode_var, width=30).pack(side=tk.LEFT, padx=4, pady=4)
        ttk.Button(mode, text="읽기",
                   command=self._on_device_get_mode).pack(side=tk.LEFT, padx=2)

        time_frame = ttk.LabelFrame(frame, text="기계 시각")
        time_frame.pack(fill=tk.X, pady=(0, 8))
        self.time_var = tk.StringVar(value="")
        ttk.Entry(time_frame, textvariable=self.time_var, width=30).pack(
            side=tk.LEFT, padx=4, pady=4)
        ttk.Button(time_frame, text="읽기",
                   command=self._on_device_get_time).pack(side=tk.LEFT, padx=2)
        ttk.Button(time_frame, text="지금 시각으로 맞추기",
                   command=self._on_device_set_time_now).pack(side=tk.LEFT, padx=2)

        ap = ttk.LabelFrame(frame, text="조리개(측정 구멍 크기)")
        ap.pack(fill=tk.X, pady=(0, 8))
        self.ap_var = tk.StringVar(value=AP_LABELS[self.aperture])
        ttk.Combobox(ap, textvariable=self.ap_var,
                     values=AP_LABELS, width=22,
                     state="readonly").pack(side=tk.LEFT, padx=4, pady=4)
        ttk.Button(ap, text="읽기",
                   command=self._on_device_get_aperture).pack(side=tk.LEFT, padx=2)
        ttk.Button(ap, text="맞추기",
                   command=self._on_device_set_aperture).pack(side=tk.LEFT, padx=2)

        svc = ttk.LabelFrame(frame, text="기타")
        svc.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(svc, text="칩 번호",
                   command=self._on_device_chipid).pack(side=tk.LEFT, padx=2)

        self._device_log("준비됐습니다. [모두 읽기]를 누르십시오.")

    def _device_log(self, text, append=True):
        self.dev_text.config(state=tk.NORMAL)
        if not append:
            self.dev_text.delete('1.0', tk.END)
        self.dev_text.insert(tk.END, text + "\n")
        self.dev_text.see(tk.END)
        self.dev_text.config(state=tk.DISABLED)

    def _on_device_read_all(self):
        if not self.connected:
            messagebox.showerror("오류", "연결되어 있지 않습니다")
            return
        self._device_log("--- 모두 읽기 ---", append=False)

        def worker():
            results = []
            checks = [
                ("GetInfo",               "GetInfo"),
                ("GetSerialNum",          "GetSerialNum"),
                ("GetFWInfo",             "GetFWInfo"),
                ("GetBLInfo",             "GetBLInfo"),
                ("GetChipId",             "GetChipId"),
                ("GetBatteryState",       "GetBatteryState"),
                ("GetDeviceMode",         "GetDeviceMode"),
                ("GetTime",               "GetTime"),
                ("GetTimeString",         "GetTimeString"),
                ("GetAperture",           "GetAperture"),
                ("GetCalibrationState",   "GetCalibrationState"),
                ("GetTimeToCalibExpired", "GetTimeToCalibExpired"),
                ("GetDeltaEParameter",    "GetDeltaEParameter"),
                ("MeasureTemperature",    "MeasureTemperature"),
            ]
            for label, fname in checks:
                fn = getattr(rm, fname, None)
                ok, val = try_call(fn)
                if fn is None:
                    results.append(f"{label:24} : <지원 안 함>")
                elif ok:
                    results.append(f"{label:24} : {val!r}")
                else:
                    results.append(f"{label:24} : 오류: {val}")

            self.after(0, lambda: self._device_log("\n".join(results), append=False))
            self.after(0, lambda: self._set_status("기계 정보를 읽었습니다"))

        threading.Thread(target=worker, daemon=True).start()

    def _on_device_battery(self):
        ok, val = try_call(getattr(rm, "GetBatteryState", None))
        self._device_log(f"Battery: {val!r}" if ok else f"Battery: 오류 {val}")

    def _on_device_deltae(self):
        ok, val = try_call(getattr(rm, "GetDeltaEParameter", None))
        self._device_log(f"DeltaE: {val!r}" if ok else f"DeltaE: 오류 {val}")

    def _on_device_get_mode(self):
        ok, val = try_call(getattr(rm, "GetDeviceMode", None))
        if ok:
            self.mode_var.set(str(val))
            self._device_log(f"Mode = {val!r}")
        else:
            self._device_log(f"GetMode: 오류 {val}")

    def _on_device_set_mode(self):
        mode = self.mode_var.get().strip()
        if not mode:
            return
        ok, val = try_call(getattr(rm, "SetDeviceMode", None), mode)
        self._device_log(f"SetMode({mode!r}) -> "
                         + ("OK" if ok else f"오류 {val}"))

    def _on_device_get_time(self):
        ok, val = try_call(getattr(rm, "GetTimeString", None))
        if not ok:
            ok, val = try_call(getattr(rm, "GetTime", None))
        if ok:
            self.time_var.set(str(val))
            self._device_log(f"Time = {val!r}")
        else:
            self._device_log(f"GetTime: 오류 {val}")

    def _on_device_set_time(self):
        t = self.time_var.get().strip()
        if not t:
            return
        ok, val = try_call(getattr(rm, "SetTime", None), t)
        self._device_log(f"SetTime({t!r}) -> " + ("OK" if ok else f"오류 {val}"))

    def _on_device_set_time_now(self):
        now = dt.datetime.now()
        ok, val = try_call(getattr(rm, "SetTime", None), now.year, now.month,
                           now.day, now.hour, now.minute, now.second)
        s = now.strftime("%Y-%m-%d %H:%M:%S")
        if ok and val:
            self.time_var.set(s)
            self._device_log(f"기계 시각을 {s} 로 맞췄습니다")
        else:
            self._device_log(f"기계 시각 맞추기 실패: {val}")

    def _on_device_get_aperture(self):
        ok, val = try_call(getattr(rm, "GetAperture", None))
        if ok:
            if isinstance(val, int) and 0 <= val <= 2:
                self.ap_var.set(AP_LABELS[val])
            self._device_log(f"조리개 = {AP_LABELS[val] if isinstance(val, int) and 0 <= val <= 2 else val!r}")
        else:
            self._device_log(f"GetAperture: 오류 {val}")

    def _on_device_set_aperture(self):
        try:
            ap = int(self.ap_var.get().split()[0])
        except Exception:
            return
        ok, val = try_call(getattr(rm, "SetAperture", None), ap)
        if ok:
            self.aperture = ap
        self._device_log(f"SetAperture({ap}) -> " + ("OK" if ok else f"오류 {val}"))

    def _on_device_chipid(self):
        ok, val = try_call(getattr(rm, "GetChipId", None))
        self._device_log(f"ChipID: {val!r}" if ok else f"ChipID: 오류 {val}")

    # ======================================================================
    #  ВКЛАДКА 4. ФАЙЛЫ
    # ======================================================================

    def _tab_files(self, nb):
        frame = ttk.Frame(nb, padding=10)
        nb.add(frame, text="기계 파일")

        top = ttk.Frame(frame)
        top.pack(fill=tk.X, pady=(0, 6))
        ttk.Button(top, text="목록 새로 고침",
                   command=self._on_files_refresh).pack(side=tk.LEFT, padx=2)
        ttk.Button(top, text="고른 파일 PC로 저장...",
                   command=self._on_files_download).pack(side=tk.LEFT, padx=2)
        ttk.Button(top, text="측정 기록 파일 저장...",
                   command=self._menu_save_dump).pack(side=tk.LEFT, padx=2)

        list_frame = ttk.Frame(frame)
        list_frame.pack(fill=tk.BOTH, expand=True)

        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL)
        self.files_list = tk.Listbox(list_frame, font=("Consolas", 10),
                                     yscrollcommand=scrollbar.set)
        scrollbar.config(command=self.files_list.yview)
        self.files_list.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self.files_status = tk.StringVar(value="[목록 새로 고침]을 누르십시오.")
        ttk.Label(frame, textvariable=self.files_status,
                  padding=(0, 6, 0, 0)).pack(anchor=tk.W)

    def _on_files_refresh(self):
        if not self.connected:
            messagebox.showerror("오류", "연결되어 있지 않습니다")
            return

        def worker():
            fn = getattr(rm, "FileDir", None)
            ok, val = try_call(fn)
            self.after(0, lambda: self._on_files_list(ok, val))

        threading.Thread(target=worker, daemon=True).start()

    def _on_files_list(self, ok, val):
        self.files_list.delete(0, tk.END)
        if not ok:
            self.files_status.set(f"오류: {val}")
            return

        files = val
        if isinstance(files, str):
            lines = files.splitlines()
        elif isinstance(files, (list, tuple)):
            lines = []
            for item in files:
                if isinstance(item, str):
                    lines.append(item)
                elif isinstance(item, dict):
                    size = item.get('size', '')
                    name = item.get('name', item.get('file', ''))
                    lines.append(f"{size:>12}  {name}" if size != '' else str(name))
                else:
                    lines.append(str(item))
        else:
            lines = [str(files)]

        for line in lines:
            self.files_list.insert(tk.END, line)

        self.files_status.set(f"파일 수: {len(lines)}")

    def _get_selected_filename(self):
        sel = self.files_list.curselection()
        if not sel:
            return None
        line = self.files_list.get(sel[0])
        parts = line.strip().split()
        if not parts:
            return None
        return parts[-1]

    def _on_files_download(self):
        name = self._get_selected_filename()
        if not name:
            messagebox.showwarning("파일", "목록에서 파일을 고르십시오")
            return
        target = filedialog.asksaveasfilename(
            title="다른 이름으로 저장", initialfile=name)
        if not target:
            return

        def worker():
            fn = getattr(rm, "FetchFile", None) or getattr(rm, "DownloadFile", None)
            ok, val = try_call(fn, name)
            if not ok:
                self.after(0, lambda: messagebox.showerror("오류", str(val)))
                return
            try:
                with open(target, 'wb') as f:
                    f.write(val)
                self.after(0, lambda: self.files_status.set(
                    f"{len(val)} 바이트를 {target} 에 저장했습니다"))
            except Exception as e:
                self.after(0, lambda e=e: messagebox.showerror("오류", str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def _on_files_upload(self):
        src = filedialog.askopenfilename(title="올릴 파일 고르기")
        if not src:
            return
        name = os.path.basename(src)
        if not messagebox.askyesno("올리기",
                                   f"{name} 을(를) RM200 에 올릴까요?\n"
                                   f"(같은 이름 파일을 덮어쓸 수 있습니다)"):
            return

        def worker():
            try:
                with open(src, 'rb') as f:
                    data = f.read()
            except Exception as e:
                self.after(0, lambda e=e: messagebox.showerror("오류", str(e)))
                return
            fn = getattr(rm, "PutFile", None) or getattr(rm, "UploadFile", None)
            if fn is None:
                self.after(0, lambda: messagebox.showerror(
                    "오류", "올리기 기능 없음"))
                return
            try:
                if fn.__name__ == "PutFile":
                    ok, val = try_call(fn, name, data)
                else:
                    ok, val = try_call(fn, name)
                self.after(0, lambda: self.files_status.set(
                    f"올리기 {name}: " + ("OK" if ok else f"오류 {val}")))
            except Exception as e:
                self.after(0, lambda e=e: messagebox.showerror("오류", str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def _on_files_delete(self):
        name = self._get_selected_filename()
        if not name:
            messagebox.showwarning("파일", "목록에서 파일을 고르십시오")
            return
        if not messagebox.askyesno("지우기", f"기계에서 {name} 을(를) 지울까요?"):
            return
        ok, val = try_call(getattr(rm, "FileDelete", None), name)
        self.files_status.set(f"지우기 {name}: " + ("OK" if ok else f"오류 {val}"))

    # ======================================================================
    #  ВКЛАДКА 5. FAN DECKS
    # ======================================================================

    def _tab_fandecks(self, nb):
        frame = ttk.Frame(nb, padding=10)
        nb.add(frame, text="팬덱(색 견본 책)")

        top = ttk.Frame(frame)
        top.pack(fill=tk.X, pady=(0, 6))
        ttk.Button(top, text="목록 새로 고침",
                   command=self._on_fd_refresh).pack(side=tk.LEFT, padx=2)
        ttk.Button(top, text="고른 팬덱 켜기",
                   command=self._on_fd_activate).pack(side=tk.LEFT, padx=2)
        ttk.Button(top, text="고른 팬덱 끄기",
                   command=self._on_fd_deactivate).pack(side=tk.LEFT, padx=2)

        # Ver 0.32: 라디오 단추 모양 — 켜짐 = 파란 동그라미, 꺼짐 = 빈 동그라미. 동그라미를 누르면 켜고 끔.
        tk.Label(frame, text="동그라미를 누르면 켜고 끕니다.   ● 파란색 = 켜짐(측정할 때 찾아봄)   ○ 빈칸 = 꺼짐",
                 font=('맑은 고딕', 11), fg='#1e3a5f').pack(anchor=tk.W, pady=(0, 4))
        list_frame = ttk.Frame(frame)
        list_frame.pack(fill=tk.BOTH, expand=True)
        self._fd_imgs = self._fd_make_imgs()
        st = ttk.Style(self)
        st.configure('Fd.Treeview', rowheight=34, font=('맑은 고딕', 12))
        st.configure('Fd.Treeview.Heading', font=('맑은 고딕', 11, 'bold'))
        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL)
        self.fd_list = ttk.Treeview(list_frame, columns=('st',), style='Fd.Treeview',
                                    selectmode='browse', yscrollcommand=scrollbar.set)
        self.fd_list.heading('#0', text='  켜기/끄기   견본 책 이름', anchor='w')
        self.fd_list.heading('st', text='상태', anchor='w')
        self.fd_list.column('#0', width=520, stretch=True)
        self.fd_list.column('st', width=220, stretch=False)
        self.fd_list.tag_configure('on', foreground='#0d47a1')
        self.fd_list.tag_configure('off', foreground='#9e9e9e')
        self.fd_list.bind('<Button-1>', self._fd_click)
        scrollbar.config(command=self.fd_list.yview)
        self.fd_list.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        self.fd_status = tk.StringVar(value="기계에 연결되어 있으면 이 칸을 열 때 저절로 목록을 읽습니다.")
        ttk.Label(frame, textvariable=self.fd_status,
                  padding=(0, 6, 0, 0)).pack(anchor=tk.W)

    def _on_fd_refresh(self):
        if not self.connected:
            messagebox.showerror("오류", "연결되어 있지 않습니다")
            return

        def worker():
            ok, val = try_call(getattr(rm, "GetFandecks", None))
            self.after(0, lambda: self._on_fd_list(ok, val))

        threading.Thread(target=worker, daemon=True).start()

    def _fd_make_imgs(self):
        """라디오 단추 그림 (켜짐 파랑, 꺼짐 빈 동그라미)."""
        from PIL import Image, ImageDraw
        out = {}
        for k in ('on', 'off', 'first'):
            im = Image.new('RGBA', (88, 88), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
            if k == 'off':
                d.ellipse((8, 8, 80, 80), outline=(150, 150, 150, 255), width=7, fill=(255, 255, 255, 255))
            else:
                d.ellipse((8, 8, 80, 80), outline=(30, 111, 217, 255), width=7, fill=(255, 255, 255, 255))
                d.ellipse((24, 24, 64, 64), fill=(30, 111, 217, 255))
            out[k] = ImageTk.PhotoImage(im.resize((24, 24), Image.LANCZOS))
        return out

    def _on_fd_list(self, ok, val):
        for iid in self.fd_list.get_children():
            self.fd_list.delete(iid)
        if not ok:
            self.fd_status.set(f"오류: {val}")
            return
        items = val if isinstance(val, (list, tuple)) else ([] if val is None else [val])
        self._fd_names = []
        self._fd_state = {}
        on = 0
        for it in items:
            if isinstance(it, (list, tuple)) and it:
                name = str(it[0]); st = it[1] if len(it) > 1 else None
            else:
                name = str(it); st = None
            k = {1: 'on', 2: 'first'}.get(st, 'off')
            on += 1 if k != 'off' else 0
            word = {'on': '켜짐', 'first': '켜짐 (먼저 찾음)', 'off': '꺼짐'}[k]
            self.fd_list.insert('', tk.END, iid=str(len(self._fd_names)), text='   ' + name,
                                image=self._fd_imgs[k], values=(word,),
                                tags=('off' if k == 'off' else 'on',))
            self._fd_names.append(name)
            self._fd_state[name] = st
        self.fd_status.set(f"기계 안 팬덱 {len(items)}개, 켜진 것 {on}개. 동그라미를 누르면 켜고 끕니다."
                           if items else "기계에서 팬덱 목록을 받지 못했습니다. [목록 새로 고침]을 눌러 보십시오.")

    def _fd_click(self, e):
        """동그라미(왼쪽 끝)를 누르면 켜짐↔꺼짐."""
        iid = self.fd_list.identify_row(e.y)
        if not iid or self.fd_list.identify_region(e.x, e.y) not in ('tree', 'cell'):
            return
        if e.x > 70:          # 이름 부분은 고르기만
            return
        self.fd_list.selection_set(iid)
        name = self._selected_fd()
        if not name:
            return 'break'
        st = getattr(self, '_fd_state', {}).get(name)
        self._fd_set(name, st not in (1, 2))
        return 'break'

    def _fd_set(self, name, on):
        if not self.connected:
            return
        ok, val = try_call(getattr(rm, "SetFandeckActive", None), name, 1 if on else 0)
        self.fd_status.set(f"{'켜기' if on else '끄기'} {name}: " + ("됐습니다" if ok and val is not False else f"하지 못했습니다 {val}"))
        self._on_fd_refresh()

    def _selected_fd(self):
        sel = self.fd_list.selection()
        if not sel:
            return None
        names = getattr(self, '_fd_names', [])
        try:
            return names[int(sel[0])]
        except Exception:
            return None

    def _on_fd_activate(self):
        name = self._selected_fd()
        if not name:
            return
        self._fd_set(name, True)

    def _on_fd_deactivate(self):
        name = self._selected_fd()
        if not name:
            return
        self._fd_set(name, False)

    def _on_fd_delete(self):
        name = self._selected_fd()
        if not name:
            return
        if not messagebox.askyesno("지우기", f"견본 책 {name} 을(를) 지울까요?"):
            return
        ok, val = try_call(getattr(rm, "DeleteFandeck", None), name)
        self.fd_status.set(f"지우기 {name}: " + ("OK" if ok else f"오류 {val}"))
        self._on_fd_refresh()

    def _on_fd_add(self):
        src = filedialog.askopenfilename(
            title="팬덱 파일(.fdk) 고르기",
            filetypes=[("Fan Deck", "*.fdk"), ("모든 파일", "*.*")])
        if not src:
            return
        name = os.path.basename(src)
        if not messagebox.askyesno("팬덱 추가",
                                   f"'{name}' 을(를) RM200 에 올릴까요?"):
            return

        def worker():
            try:
                with open(src, 'rb') as f:
                    data = f.read()
            except Exception as e:
                self.after(0, lambda e=e: messagebox.showerror("오류", str(e)))
                return

            fn = getattr(rm, "PutFile", None)
            if fn is None:
                self.after(0, lambda: messagebox.showerror(
                    "오류", "올리기 기능 없음"))
                return

            ok, val = try_call(fn, name, data)
            if ok:
                self.after(0, lambda: self.fd_status.set(
                    f"팬덱 '{name}' 을(를) 올렸습니다. [목록 새로 고침]을 누르십시오."))
                self.after(0, self._on_fd_refresh)
            else:
                self.after(0, lambda: self.fd_status.set(
                    f"올리기 오류: {val}"))

        threading.Thread(target=worker, daemon=True).start()

    # ======================================================================
    #  ВКЛАДКА 6. КАЛИБРОВКА
    # ======================================================================

    def _tab_calibration(self, nb):
        frame = ttk.Frame(nb, padding=10)
        nb.add(frame, text="교정")

        info = ttk.LabelFrame(frame, text="상태")
        info.pack(fill=tk.X, pady=(0, 8))

        self.cal_text = tk.Text(info, height=10, font=("Consolas", 10),
                                state=tk.DISABLED, wrap=tk.NONE)
        self.cal_text.pack(fill=tk.X, padx=4, pady=4)

        row = ttk.Frame(info)
        row.pack(fill=tk.X, padx=4, pady=(0, 4))
        ttk.Button(row, text="교정 상태 보기",
                   command=self._on_cal_state).pack(side=tk.LEFT, padx=2)
        ttk.Button(row, text="교정 만료까지 남은 시간",
                   command=self._on_cal_expiry).pack(side=tk.LEFT, padx=2)
        tk.Button(frame, text="0점 맞추기 안내 (기계 단추로, 끝나면 PC가 알려 줌)", command=self._auto_calibrate,
                  font=('맑은 고딕', 13, 'bold'), bg='#1e6fd9', fg='white', relief=tk.FLAT,
                  activebackground='#1557b0', activeforeground='white', cursor='hand2',
                  padx=18, pady=8).pack(anchor='w', pady=(0, 10))


        vers = ttk.LabelFrame(frame, text="Versions.dat")
        vers.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(vers, text="버전 목록(Versions.dat) 읽기",
                   command=self._on_cal_read_versions).pack(side=tk.LEFT, padx=2)

        self._cal_log("준비됐습니다.")

    def _cal_log(self, text, append=True):
        self.cal_text.config(state=tk.NORMAL)
        if not append:
            self.cal_text.delete('1.0', tk.END)
        self.cal_text.insert(tk.END, text + "\n")
        self.cal_text.see(tk.END)
        self.cal_text.config(state=tk.DISABLED)

    def _on_cal_state(self):
        ok, val = try_call(getattr(rm, "GetCalibrationState", None))
        self._cal_log(f"CalibState: {val!r}" if ok else f"오류: {val}")

    def _on_cal_expiry(self):
        ok, val = try_call(getattr(rm, "GetTimeToCalibExpired", None))
        self._cal_log(f"TimeToCalibExpired: {val!r}" if ok else f"오류: {val}")

    def _on_cal_backup(self):
        try:
            mode = int(self.cal_mode_var.get())
        except Exception:
            mode = 0
        ok, val = try_call(getattr(rm, "BackupCalibData", None), mode)
        self._cal_log(f"BackupCalibData({mode}) -> "
                      + ("OK" if ok else f"오류 {val}"))

    def _on_cal_read_versions(self):
        def worker():
            fn = getattr(rm, "ReadVersionsDotDat", None)
            ok, val = try_call(fn)
            if not ok:
                self.after(0, lambda: self._cal_log(f"오류: {val}"))
                return
            self.after(0, lambda: self._cal_log(repr(val)[:2000], append=False))

        threading.Thread(target=worker, daemon=True).start()

    # ======================================================================
    #  ВКЛАДКА 7. ЭКРАН И КЛАВИАТУРА
    # ======================================================================

    def _tab_screen_keys(self, nb):
        frame = ttk.Frame(nb, padding=10)
        nb.add(frame, text="기계 화면")

        screen = ttk.LabelFrame(frame, text="기계 화면(LCD)")
        screen.pack(fill=tk.X, pady=(0, 8))
        ttk.Button(screen, text="화면 사진 저장...",
                   command=self._on_screen_screenshot).pack(side=tk.LEFT, padx=4, pady=4)
        ttk.Button(screen, text="화면 원자료(기록창)",
                   command=self._on_screen_lcd_data).pack(side=tk.LEFT, padx=4, pady=4)
        ttk.Button(screen, text="화면 사진 창으로 보기",
                   command=self._on_screen_show).pack(side=tk.LEFT, padx=4, pady=4)

        # Ver 0.22: 이 칸 안에서 기계 화면 보며 단추 누르기
        rbox = tk.Frame(frame, bg='#ffffff', highlightthickness=1, highlightbackground='#d5dbe5')
        rbox.pack(fill=tk.X, pady=(0, 8))
        self._rm_tab_id = str(frame)
        rleft = tk.Frame(rbox, bg='#ffffff'); rleft.pack(side=tk.LEFT, anchor='n')
        self._rm_tab_panel = self._rm_build(
            rleft, "기계 원격 단추: 기계 화면이 1초마다 보입니다.\n"
                   "단추, 키보드 화살표·Enter, 화면 위 마우스 휠로 기계 메뉴(설정·찾기·팬덱 등)를 움직입니다.")
        rright = tk.Frame(rbox, bg='#ffffff'); rright.pack(side=tk.LEFT, fill=tk.BOTH, expand=True,
                                                           padx=(6, 12), pady=10)
        self._devmenu_build(rright)
        self.after(1500, lambda: self._remote_poll(self._rm_tab_panel))
        self.keys_log = tk.Text(frame, height=4, font=("Consolas", 10),
                                state=tk.DISABLED, wrap=tk.NONE)
        self.keys_log.pack(fill=tk.BOTH, expand=True)

    def _keys_print(self, text):
        self.keys_log.config(state=tk.NORMAL)
        self.keys_log.insert(tk.END, text + "\n")
        self.keys_log.see(tk.END)
        self.keys_log.config(state=tk.DISABLED)

    def _on_screen_screenshot(self):
        target = filedialog.asksaveasfilename(
            title="화면 사진 저장", initialfile="screenshot.png",
            defaultextension=".png",
            filetypes=[("PNG", "*.png"), ("BMP", "*.bmp"), ("모든 파일", "*.*")])
        if not target:
            return

        def worker():
            fn = getattr(rm, "SaveScreenshot", None)
            ok, val = try_call(fn, target)
            if not ok:
                self.after(0, lambda: self._keys_print(f"SaveScreenshot: {val}"))
                return
            self.after(0, lambda: self._keys_print(f"Screenshot: {target}"))

        threading.Thread(target=worker, daemon=True).start()

    def _on_screen_show(self):
        if not HAS_PIL:
            messagebox.showerror("오류", "Pillow(그림 부품)가 없습니다")
            return

        target = filedialog.asksaveasfilename(
            title="임시 화면 사진", initialfile="temp_screen.bmp",
            defaultextension=".bmp",
            filetypes=[("BMP", "*.bmp")])
        if not target:
            return

        def worker():
            fn = getattr(rm, "SaveScreenshot", None)
            ok, val = try_call(fn, target)
            if not ok:
                self.after(0, lambda: messagebox.showerror("오류", str(val)))
                return

            try:
                img = Image.open(target)
                img = img.resize((640, 480), Image.NEAREST)
                photo = ImageTk.PhotoImage(img)

                top = tk.Toplevel(self)
                top.title("기계 화면 사진")
                label = ttk.Label(top, image=photo)
                label.image = photo
                label.pack()
            except Exception as e:
                self.after(0, lambda e=e: messagebox.showerror("오류", str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def _on_screen_lcd_data(self):
        def worker():
            fn = getattr(rm, "GetLcdData", None)
            ok, val = try_call(fn)
            if ok:
                if isinstance(val, (bytes, bytearray)):
                    self.after(0, lambda: self._keys_print(
                        f"화면 원자료: {len(val)} 바이트"))
                else:
                    self.after(0, lambda: self._keys_print(
                        f"GetLcdData: {str(val)[:500]}"))
            else:
                self.after(0, lambda: self._keys_print(f"오류: {val}"))

        threading.Thread(target=worker, daemon=True).start()

    def _on_key_press(self, code):
        def worker():
            fn = getattr(rm, "GenerateKeyboardEvent", None)
            ok, val = try_call(fn, code)
            if ok:
                self.after(0, lambda: self._keys_print(
                    f"GenerateKeyboardEvent({code}) -> OK"))
            else:
                self.after(0, lambda: self._keys_print(
                    f"GenerateKeyboardEvent({code}) -> 오류: {val}"))

        threading.Thread(target=worker, daemon=True).start()

    def _on_keys_get_code(self):
        fn = getattr(rm, "GetKeyCode", None)
        ok, val = try_call(fn)
        if ok:
            self._keys_print(f"GetKeyCode: {val:#x} ({val})")
        else:
            self._keys_print(f"단추 상태 오류: {val}")

    # ======================================================================
    #  ВКЛАДКА 8. PREVIEW
    # ======================================================================

    # ======================================================================
    #  Ver 0.9: 팬톤 색 보기
    # ======================================================================
    SW_W, SW_H, SW_GAP = 86, 64, 6

    # ======================================================================
    #  Ver 0.21: 이색 관리 장부 (CM 기준색 대비 입고마다 ΔE 기록)
    # ======================================================================
    CM_FILE = None

    def _cm_path(self):
        return os.path.join(os.path.dirname(os.path.abspath(PALETTES_FILE)), 'cm_log.json')

    def _cm_load(self):
        import shutil
        self.cm = {'items': []}
        path = self._cm_path()
        if os.path.exists(path):
            try:
                with open(path, encoding='utf-8') as f:
                    self.cm = json.load(f)
            except Exception:
                try:
                    shutil.copy2(path, path + dt.datetime.now().strftime('.손상_%Y%m%d_%H%M%S.json'))
                except Exception:
                    pass
                self.cm = {'items': []}
        self._cm_norm()
        try:
            self._hist_last = getattr(self, '_hist_last', {}); self._hist_last['cm'] = self._hist_map('cm')
        except Exception:
            pass

    def _cm_norm(self):
        """Ver 0.58: 묶음·시료 모양 다듬기 — 시료 번호(잰 차례), 키, 예전 기준값은 그대로 둠."""
        items = [it for it in (self.cm.get('items') or []) if isinstance(it, dict) and it.get('name')]
        for it in items:
            recs = [r for r in (it.get('records') or []) if isinstance(r, dict)]
            if any(not r.get('no') for r in recs):
                used = max([int(r.get('no') or 0) for r in recs] + [0])
                for r in sorted((r for r in recs if not r.get('no')), key=lambda r: str(r.get('date'))):
                    used += 1; r['no'] = used
            for r in recs:
                r.setdefault('_k', f"{r.get('date')}|{r.get('lot')}")
            it['records'] = recs
            it.setdefault('ok', 1.0); it.setdefault('warn', 3.0)
        self.cm = {'items': items}

    def _cm_save(self):
        path = self._cm_path()
        try:
            tmp = path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(self.cm, f, indent=1, ensure_ascii=False)
            if os.path.exists(path):
                try:
                    os.replace(path, path + '.bak')
                except Exception:
                    pass
            os.replace(tmp, path)
            self._hist_note('cm')
            self._cloud_kick()
        except Exception as e:
            messagebox.showerror("이색 관리", f"저장하지 못했습니다: {e}")

    # ======================================================================
    #  Ver 0.58: 이색 관리 (맨 앞 칸). 묶음마다 시료 1~N번, 아무 시료나 원본으로, 합격·불합격 드롭다운.
    #  모바일 폰 앱과 같은 공용 문서(rm200/cm)를 씀: item = {master, ref(시료 키), ok, warn(불합격 시작), records}
    # ======================================================================
    CM_OK_LIST = ['0.3', '0.5', '0.7', '0.8', '1', '1.2', '1.5', '2', '2.5', '3']
    CM_BAD_LIST = ['1', '1.5', '2', '2.5', '3', '3.5', '4', '5', '6', '8']

    def _tab_cm(self, nb):
        self._cm_load()
        frame = ttk.Frame(nb, padding=8)
        nb.add(frame, text="이색 관리")
        self._cm_frame = frame
        top = ttk.Frame(frame); top.pack(fill=tk.X)
        ttk.Label(top, text="비교 묶음:", font=('맑은 고딕', 11, 'bold')).pack(side=tk.LEFT)
        self.cm_var = tk.StringVar()
        self.cm_combo = ttk.Combobox(top, textvariable=self.cm_var, state='readonly', width=28,
                                     font=('맑은 고딕', 11))
        self.cm_combo.pack(side=tk.LEFT, padx=(4, 6))
        self.cm_combo.bind('<<ComboboxSelected>>', lambda e: self._cm_refresh())
        ttk.Button(top, text="새 묶음", command=self._cm_add_item).pack(side=tk.LEFT, padx=2)
        ttk.Button(top, text="묶음 지우기", command=self._cm_del_item).pack(side=tk.LEFT, padx=2)
        ttk.Label(top, text="    합격 ΔE ≤", font=('맑은 고딕', 11)).pack(side=tk.LEFT)
        self.cm_ok = tk.StringVar(value="1")
        cb1 = ttk.Combobox(top, textvariable=self.cm_ok, values=self.CM_OK_LIST, width=5, state='readonly',
                           font=('맑은 고딕', 11))
        cb1.pack(side=tk.LEFT, padx=2)
        ttk.Label(top, text="  불합격 ΔE ≥", font=('맑은 고딕', 11)).pack(side=tk.LEFT)
        self.cm_warn = tk.StringVar(value="3")
        cb2 = ttk.Combobox(top, textvariable=self.cm_warn, values=self.CM_BAD_LIST, width=5, state='readonly',
                           font=('맑은 고딕', 11))
        cb2.pack(side=tk.LEFT, padx=2)
        for c in (cb1, cb2):
            c.bind('<<ComboboxSelected>>', lambda e: self._cm_save_tol())
        ttk.Label(top, text=" (그 사이는 주의)", foreground='#666').pack(side=tk.LEFT)
        act = ttk.Frame(frame); act.pack(fill=tk.X, pady=(8, 4))

        def big(t, cmd, bg):
            tk.Button(act, text=t, command=cmd, relief=tk.FLAT, padx=12, pady=4, font=('맑은 고딕', 11, 'bold'),
                      bg=bg, fg='white', activebackground=bg, activeforeground='white',
                      cursor='hand2').pack(side=tk.LEFT, padx=(0, 6))
        big("지금 재서 시료로 넣기", self._cm_measure_add, '#2e7d32')
        big("고른 시료를 원본으로", self._cm_set_ref, '#1e3a6e')
        ttk.Button(act, text="컬러 찾기 칸 오른쪽 색을 시료로", command=lambda: self._cm_record('smp')).pack(side=tk.LEFT, padx=3)
        ttk.Button(act, text="왼쪽 색을 시료로", command=lambda: self._cm_record('ref')).pack(side=tk.LEFT, padx=3)
        ttk.Button(act, text="이름 바꾸기", command=self._cm_rename).pack(side=tk.LEFT, padx=3)
        ttk.Button(act, text="고른 시료 지우기", command=self._cm_del_rec).pack(side=tk.LEFT, padx=3)
        ttk.Button(act, text="엑셀로 내보내기...", command=self._cm_export).pack(side=tk.LEFT, padx=3)
        mrow = tk.Frame(frame); mrow.pack(fill=tk.X, pady=(2, 2))
        self.cm_master_cv = tk.Canvas(mrow, width=120, height=44, highlightthickness=1, highlightbackground='#888')
        self.cm_master_cv.pack(side=tk.LEFT, padx=(0, 8))
        self.cm_info = tk.StringVar(value="")
        ttk.Label(mrow, textvariable=self.cm_info, font=('맑은 고딕', 11, 'bold'), foreground='#1e3a5f',
                  justify=tk.LEFT).pack(side=tk.LEFT, anchor='w')
        self.cm_sum = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.cm_sum, font=('맑은 고딕', 11)).pack(anchor='w')
        body = ttk.Frame(frame); body.pack(fill=tk.BOTH, expand=True, pady=(4, 0))
        cols = ('no', 'date', 'lot', 'dE', 'verdict', 'dir', 'dL', 'da', 'db', 'src')
        self.cm_tree = ttk.Treeview(body, columns=cols, show='headings', height=10, selectmode='extended')
        for c, t, w in (('no', '번호', 60), ('date', '잰 때', 130), ('lot', '이름·로트', 170), ('dE', 'ΔE2000', 70),
                        ('verdict', '판정', 70), ('dir', '원본보다', 180), ('dL', 'ΔL 밝기', 65),
                        ('da', 'Δa 빨강', 65), ('db', 'Δb 노랑', 65), ('src', '넣은 곳', 80)):
            self.cm_tree.heading(c, text=t)
            self.cm_tree.column(c, width=w, anchor='w' if c in ('date', 'lot', 'dir', 'src') else 'center')
        for tg, bg in (('ok', '#e6f4e6'), ('warn', '#fff3e0'), ('bad', '#fde4e4'), ('ref', '#dfe8f7')):
            self.cm_tree.tag_configure(tg, background=bg)
        self.cm_tree.pack(side=tk.TOP, fill=tk.X)
        self.cm_tree.bind('<Double-1>', lambda e: self._cm_set_ref())
        self.cm_chart = tk.Canvas(body, height=200, bg='#ffffff', highlightthickness=1,
                                  highlightbackground='#d5dbe5')
        self.cm_chart.pack(side=tk.TOP, fill=tk.BOTH, expand=True, pady=(8, 0))
        self.cm_chart.bind('<Configure>', lambda e: self._cm_draw_chart())
        tk.Label(frame, text="시료를 두 번 누르거나 고른 뒤 [고른 시료를 원본으로]를 누르면 원본이 바뀌고 모든 시료가 다시 매겨집니다. "
                 "모바일 폰 앱 [이색 관리]와 같은 자료입니다.", fg='#666', font=('맑은 고딕', 9)).pack(anchor='w', pady=(4, 0))
        self._cm_fill_combo()

    @staticmethod
    def _cm_is_item(v):
        return isinstance(v, dict) and ('records' in v or 'master' in v)

    def _cm_item(self):
        n = self.cm_var.get()
        for it in self.cm['items']:
            if it['name'] == n:
                return it
        return None

    def _cm_fill_combo(self, select=None):
        names = [it['name'] for it in self.cm['items']]
        self.cm_combo['values'] = names
        if select in names:
            self.cm_var.set(select)
        elif self.cm_var.get() not in names:
            self.cm_var.set(names[-1] if names else '')
        self._cm_refresh()

    def _cm_tol(self, it=None):
        it = it or self._cm_item() or {}
        return float(it.get('ok', 1.0) or 1.0), float(it.get('warn', 3.0) or 3.0)

    def _cm_verdict(self, dE, it=None):
        ok, bad = self._cm_tol(it)
        return '합격' if dE <= ok else '주의' if dE < bad else '불합격'

    @staticmethod
    def _cm_dir(dL, da, db):
        out = []
        if abs(dL) >= 0.5:
            out.append("더 밝음" if dL > 0 else "더 어두움")
        if abs(da) >= 0.5:
            out.append("더 붉음" if da > 0 else "더 초록빛")
        if abs(db) >= 0.5:
            out.append("더 누러움" if db > 0 else "더 푸름")
        return ", ".join(out) or "거의 같음"

    @staticmethod
    def _cm_key(r):
        return r.get('_k') or f"{r.get('date')}|{r.get('lot')}"

    def _cm_recs(self, it):
        rs = [r for r in it.get('records', []) if isinstance(r, dict) and r.get('lab')]
        rs.sort(key=lambda r: (r.get('no') or 10 ** 9, str(r.get('date'))))
        return rs

    def _cm_fix(self, it):
        """원본 기준으로 모든 시료의 차이 값을 다시 매김(앱·예전 판도 같은 값을 봄)."""
        m = it.get('master')
        if not m:
            return
        mL, ma, mb = m
        for r in it.get('records', []):
            if r.get('lab'):
                L, a, b = r['lab']
                r['dE'] = round(de2000(mL, ma, mb, L, a, b), 3)
                r['dL'], r['da'], r['db'] = L - mL, a - ma, b - mb

    def _cm_refresh(self):
        it = self._cm_item()
        self.cm_tree.delete(*self.cm_tree.get_children())
        self.cm_master_cv.delete('all')
        self.cm_sum.set("")
        if not it:
            self.cm_info.set("비교 묶음이 없습니다. [새 묶음]을 누르거나 [지금 재서 시료로 넣기]를 누르면 오늘 날짜 묶음이 생깁니다.")
            self._cm_draw_chart()
            return
        ok, bad = self._cm_tol(it)
        self.cm_ok.set(f"{ok:g}"); self.cm_warn.set(f"{bad:g}")
        m = it.get('master')
        rs = self._cm_recs(it)
        refr = next((r for r in rs if self._cm_key(r) == it.get('ref')), None)
        if not m:
            self.cm_info.set(f"'{it['name']}': 아직 시료가 없습니다. 처음 넣는 시료가 1번 원본이 됩니다.")
        else:
            self.cm_master_cv.create_rectangle(0, 0, 122, 46, fill='#%02x%02x%02x' % lab_to_rgb(*m), outline='')
            who = (f"{refr.get('no', '')}번 {refr.get('lot', '')}" if refr else "처음 등록한 기준색")
            self.cm_info.set(f"원본 ★ {who}   L {m[0]:.2f}  a {m[1]:.2f}  b {m[2]:.2f}   시료 {len(rs)}개")
        cnt = {'합격': 0, '주의': 0, '불합격': 0}
        for i, r in enumerate(rs):
            L, a, b = r['lab']
            isref = refr is r
            if m:
                dE = de2000(m[0], m[1], m[2], L, a, b); dL, da, db = L - m[0], a - m[1], b - m[2]
            else:
                dE = dL = da = db = 0.0
            v = '★ 원본' if isref else self._cm_verdict(dE, it)
            if not isref and m:
                cnt[v] += 1
            tg = 'ref' if isref else {'합격': 'ok', '주의': 'warn', '불합격': 'bad'}[v]
            self.cm_tree.insert('', 'end', iid=self._cm_key(r), tags=(tg,), values=(
                r.get('no', ''), r.get('date', ''), r.get('lot', ''), '' if isref else f"{dE:.2f}", v,
                '' if isref else self._cm_dir(dL, da, db), f"{dL:+.2f}", f"{da:+.2f}", f"{db:+.2f}", r.get('src', '')))
        if m and rs:
            self.cm_sum.set(f"합격 {cnt['합격']}   ·   주의 {cnt['주의']}   ·   불합격 {cnt['불합격']}   (합격 ΔE ≤ {ok:g}, 불합격 ΔE ≥ {bad:g})")
        self._cm_draw_chart()

    def _cm_draw_chart(self):
        c = getattr(self, 'cm_chart', None)
        if c is None:
            return
        c.delete('all')
        it = self._cm_item()
        W = max(300, c.winfo_width()); H = max(150, c.winfo_height())
        rs = self._cm_recs(it) if it else []
        if not it or not it.get('master') or len(rs) < 2:
            c.create_text(W / 2, H / 2, text="시료가 2개 넘게 쌓이면 여기에 번호별 ΔE 그래프가 나옵니다",
                          fill='#999', font=('맑은 고딕', 11))
            return
        ok, bad = self._cm_tol(it)
        m = it['master']
        des = [de2000(m[0], m[1], m[2], *r['lab']) for r in rs]
        ymax = max(bad * 1.4, max(des) * 1.15, 1.0)
        x0, x1, y0, y1 = 60, W - 20, 20, H - 30

        def Y(v):
            return y1 - (y1 - y0) * v / ymax
        c.create_rectangle(x0, Y(ok), x1, y1, fill='#eef8ee', outline='')
        c.create_rectangle(x0, Y(bad), x1, Y(ok), fill='#fff6e6', outline='')
        c.create_rectangle(x0, y0, x1, Y(bad), fill='#fdeeee', outline='')
        c.create_line(x0, y1, x1, y1, fill='#888'); c.create_line(x0, y0, x0, y1, fill='#888')
        for v, t in ((0, '0'), (ok, f"합격 {ok:g}"), (bad, f"불합격 {bad:g}")):
            c.create_line(x0, Y(v), x1, Y(v), fill='#bbb', dash=(3, 3))
            c.create_text(x0 - 4, Y(v), text=t, anchor='e', font=('맑은 고딕', 8), fill='#555')
        n = len(rs)
        pts = [(x0 + 20 + (x1 - x0 - 40) * (i / max(1, n - 1)), Y(d)) for i, d in enumerate(des)]
        c.create_line(*[v for p in pts for v in p], fill='#1e6fd9', width=2)
        for (x, y), r, d in zip(pts, rs, des):
            isref = self._cm_key(r) == it.get('ref')
            col = '#1e3a6e' if isref else '#2e7d32' if d <= ok else '#ef6c00' if d < bad else '#c62828'
            c.create_oval(x - 5, y - 5, x + 5, y + 5, fill=col, outline='white')
            c.create_text(x, y1 + 12, text=str(r.get('no', '')), font=('맑은 고딕', 8), fill='#555')
        c.create_text(x0, 8, anchor='w', text="시료 번호마다 원본과의 차이 ΔE2000 (낮을수록 같음)",
                      font=('맑은 고딕', 9, 'bold'), fill='#1e3a5f')

    def _cm_add_item(self, name=None):
        if name is None:
            name = simpledialog.askstring("새 비교 묶음", "묶음 이름 (예: LVS-1814 11월 납품):", parent=self)
        if not name or not name.strip():
            return None
        name = name.strip()
        if any(it['name'] == name for it in self.cm['items']):
            self._cm_fill_combo(select=name)
            return name
        self.cm['items'].append({'name': name, 'master': None, 'ref': None,
                                 'created': dt.datetime.now().strftime('%Y-%m-%d %H:%M'),
                                 'ok': 1.0, 'warn': 3.0, 'records': []})
        self._cm_save()
        self._cm_fill_combo(select=name)
        return name

    def _cm_del_item(self):
        it = self._cm_item()
        if not it:
            return
        if not messagebox.askyesno("묶음 지우기",
                                   f"'{it['name']}' 과 시료 {len(it.get('records', []))}개를 지울까요?"):
            return
        self.cm['items'].remove(it)
        self._cm_save()
        self._cm_fill_combo()

    def _cm_save_tol(self):
        it = self._cm_item()
        if not it:
            return
        try:
            ok = float(self.cm_ok.get()); bad = float(self.cm_warn.get())
            if not (0 < ok < bad):
                raise ValueError
        except Exception:
            messagebox.showerror("이색 관리", "불합격 값은 합격 값보다 커야 합니다.")
            self._cm_refresh()
            return
        it['ok'], it['warn'] = ok, bad
        self._cm_save()
        self._cm_refresh()
        self._set_status(f"'{it['name']}' 기준: 합격 ΔE ≤ {ok:g}, 불합격 ΔE ≥ {bad:g} — 모든 시료를 다시 매겼습니다")

    def cm_add_sample(self, lab, lot='', src='PC', n=1):
        """시료 하나를 지금 묶음에 다음 번호로 넣음(묶음 없으면 오늘 날짜로 만듦). 첫 시료는 원본."""
        it = self._cm_item()
        if not it:
            self._cm_add_item(f"이색 {dt.date.today():%Y-%m-%d}")
            it = self._cm_item()
        recs = it.setdefault('records', [])
        no = max([int(r.get('no') or 0) for r in recs] + [0]) + 1
        date = dt.datetime.now().strftime('%Y-%m-%d %H:%M')
        lot = lot or f"시료 {no}"
        r = {'no': no, 'date': date, 'lot': lot, 'lab': [round(float(x), 3) for x in lab], 'n': n, 'src': src,
             'who': getattr(self, '_pc_name', 'PC')}
        k = f"{date}|{lot}"
        keys = {self._cm_key(x) for x in recs}
        while k in keys:
            k += '+'
        r['_k'] = k
        recs.append(r)
        if not it.get('master'):
            it['master'] = list(r['lab']); it['ref'] = k
        self._cm_fix(it)
        self._cm_save()
        self._cm_refresh()
        dE = de2000(*it['master'], *r['lab'])
        v = '원본' if it.get('ref') == k else self._cm_verdict(dE, it)
        self._set_status(f"'{it['name']}' {no}번 시료를 넣었습니다: ΔE {dE:.2f} ({v})")
        return r

    def _cm_record(self, side='smp'):
        ms = self.state_data[side]['measurements']
        if not ms:
            messagebox.showinfo("이색 관리", f"[컬러 찾기·비교] {'오른쪽' if side == 'smp' else '왼쪽'} 칸에 시료를 먼저 재 넣으십시오.")
            return
        lot = simpledialog.askstring("시료 넣기", "시료 이름이나 로트 (비워 두면 '시료 번호'):", parent=self)
        if lot is None:
            return
        L, a, b = (sum(m[i] for m in ms) / len(ms) for i in range(3))
        self.cm_add_sample((L, a, b), lot.strip(), 'PC', len(ms))

    def _cm_measure_add(self):
        """Ver 0.58: 지금 기계로 재서 바로 다음 번호 시료로 넣음."""
        if not self.connected:
            messagebox.showerror("이색 관리", "RM200 과 연결되어 있지 않습니다")
            return
        if self.busy:
            return
        before = len(self.state_data['smp']['measurements'])
        self._on_measure('smp')
        t0 = time.time()

        def wait():
            ms = self.state_data['smp']['measurements']
            if len(ms) > before:
                self.cm_add_sample(ms[-1], '', 'PC')
                return
            if time.time() - t0 > 90 or (not self.busy and time.time() - t0 > 3):
                self._set_status("재지 못해 시료를 넣지 않았습니다")
                return
            self.after(500, wait)
        self.after(800, wait)

    def _cm_sel_keys(self):
        return list(self.cm_tree.selection())

    def _cm_set_ref(self):
        it = self._cm_item(); sel = self._cm_sel_keys()
        if not it or len(sel) != 1:
            messagebox.showinfo("원본 바꾸기", "원본으로 삼을 시료 하나를 표에서 고르십시오.")
            return
        r = next((x for x in it.get('records', []) if self._cm_key(x) == sel[0]), None)
        if not r:
            return
        it['master'] = list(r['lab']); it['ref'] = self._cm_key(r)
        self._cm_fix(it)
        self._cm_save()
        self._cm_refresh()
        self._set_status(f"{r.get('no', '')}번을 원본으로 바꿨습니다. 모든 시료를 다시 매겼습니다")

    def _cm_rename(self):
        it = self._cm_item(); sel = self._cm_sel_keys()
        if not it or len(sel) != 1:
            return
        r = next((x for x in it.get('records', []) if self._cm_key(x) == sel[0]), None)
        if not r:
            return
        v = simpledialog.askstring("이름 바꾸기", "시료 이름·로트:", initialvalue=r.get('lot', ''), parent=self)
        if v is None:
            return
        r['_k'] = self._cm_key(r)
        r['lot'] = v.strip()
        self._cm_save()
        self._cm_refresh()

    def _cm_del_rec(self):
        it = self._cm_item(); sel = set(self._cm_sel_keys())
        if not it or not sel:
            return
        if not messagebox.askyesno("시료 지우기", f"고른 시료 {len(sel)}개를 지울까요?"):
            return
        it['records'] = [r for r in it.get('records', []) if self._cm_key(r) not in sel]
        if it.get('ref') in sel:
            it['ref'] = None
            messagebox.showinfo("시료 지우기", "원본 시료를 지웠습니다. 원본 색 값은 남겨 두었습니다.\n다른 시료를 골라 [고른 시료를 원본으로]를 누르십시오.")
        self._cm_save()
        self._cm_refresh()

    def _cm_export(self, path=None):
        it = self._cm_item()
        if not it:
            return
        if path is None:
            path = filedialog.asksaveasfilename(
                title="엑셀로 내보내기", defaultextension=".csv",
                initialfile=f"이색관리_{it['name']}_{dt.datetime.now():%Y%m%d}.csv",
                filetypes=[("엑셀에서 열리는 CSV", "*.csv")])
        if not path:
            return
        import csv
        ok, bad = self._cm_tol(it)
        m = it.get('master') or [0, 0, 0]
        with open(path, 'w', encoding='utf-8-sig', newline='') as f:
            w = csv.writer(f)
            w.writerow(['비교 묶음', it['name'], '원본 L', f"{m[0]:.3f}", '원본 a', f"{m[1]:.3f}", '원본 b', f"{m[2]:.3f}",
                        '합격 ΔE≤', ok, '불합격 ΔE≥', bad])
            w.writerow([])
            w.writerow(['번호', '잰 때', '이름·로트', 'L', 'a', 'b', 'ΔE2000', 'ΔL', 'Δa', 'Δb', '판정', '원본보다', '넣은 곳'])
            for r in self._cm_recs(it):
                L, a, b = r['lab']
                isref = self._cm_key(r) == it.get('ref')
                dE = de2000(*m, L, a, b)
                w.writerow([r.get('no', ''), r.get('date', ''), r.get('lot', '')] + [f"{x:.3f}" for x in r['lab']] +
                           [f"{dE:.2f}", f"{L - m[0]:+.2f}", f"{a - m[1]:+.2f}", f"{b - m[2]:+.2f}",
                            '원본' if isref else self._cm_verdict(dE, it),
                            '' if isref else self._cm_dir(L - m[0], a - m[1], b - m[2]), r.get('src', '')])
        self._set_status(f"내보냈습니다: {path}")

    def _tab_pantone(self, nb):
        frame = ttk.Frame(nb, padding=8)
        nb.add(frame, text="팬톤 색 보기")
        nb.insert(2, frame)
        decks = pantone_decks()
        top = ttk.Frame(frame); top.pack(fill=tk.X)
        ttk.Label(top, text="팬덱:", font=('맑은 고딕', 11)).pack(side=tk.LEFT)
        names = ['모든 팬덱'] + [f"{d['ko']}  ({len(d['colors'])}색)" for d in decks]
        self.pt_deck_var = tk.StringVar(value=names[1] if len(names) > 1 else names[0])
        cb = ttk.Combobox(top, textvariable=self.pt_deck_var, values=names, state='readonly',
                          width=34, font=('맑은 고딕', 11))
        cb.pack(side=tk.LEFT, padx=(4, 14))
        cb.bind('<<ComboboxSelected>>', lambda e: self._pt_fill())
        ttk.Label(top, text="번호·이름 찾기:", font=('맑은 고딕', 11)).pack(side=tk.LEFT)
        self.pt_q = tk.StringVar()
        ent = ttk.Entry(top, textvariable=self.pt_q, width=18, font=('맑은 고딕', 11))
        ent.pack(side=tk.LEFT, padx=4)
        ent.bind('<Return>', lambda e: self._pt_fill())
        ttk.Button(top, text="찾기", command=self._pt_fill).pack(side=tk.LEFT, padx=(0, 14))
        ttk.Button(top, text="비교색과 가장 가까운 팬톤", command=lambda: self._pt_nearest('smp')).pack(side=tk.LEFT, padx=2)
        ttk.Button(top, text="기준색과 가장 가까운 팬톤", command=lambda: self._pt_nearest('ref')).pack(side=tk.LEFT, padx=2)
        self.pt_info = tk.StringVar(value="")
        ttk.Label(frame, textvariable=self.pt_info, font=('맑은 고딕', 10), foreground='#555').pack(fill=tk.X, pady=(6, 2))
        body = ttk.Frame(frame); body.pack(fill=tk.BOTH, expand=True)
        self.pt_canvas = tk.Canvas(body, bg='#ffffff', highlightthickness=0)
        sb = ttk.Scrollbar(body, orient=tk.VERTICAL, command=self.pt_canvas.yview)
        self.pt_canvas.configure(yscrollcommand=sb.set)
        sb.pack(side=tk.RIGHT, fill=tk.Y); self.pt_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.pt_canvas.bind('<Configure>', lambda e: self._pt_layout())
        self.pt_canvas.bind_all('<MouseWheel>', self._pt_wheel, add='+')
        side = tk.Frame(body, width=260, bg='#f4f6fa'); side.pack(side=tk.RIGHT, fill=tk.Y, padx=(8, 0))
        side.pack_propagate(False)
        self.pt_big = tk.Canvas(side, width=240, height=150, bg='#ffffff', highlightthickness=1,
                                highlightbackground='#ccc')
        self.pt_big.pack(padx=10, pady=(10, 6))
        self.pt_sel_var = tk.StringVar(value="색 칸을 누르면\n여기에 자세히 나옵니다")
        tk.Label(side, textvariable=self.pt_sel_var, bg='#f4f6fa', justify=tk.LEFT, anchor='w',
                 font=('맑은 고딕', 10), wraplength=240).pack(fill=tk.X, padx=10)
        self.pt_big.bind('<Button-1>', lambda e: self._pt_full())
        self.pt_big.configure(cursor='hand2')
        for txt, cmd in (("⛶ 화면 가득 보기 (물건에 대 보기)", lambda: self._pt_full()),
                         ("기준색으로 넣기", lambda: self._pt_put('ref')),
                         ("비교색으로 넣기", lambda: self._pt_put('smp')),
                         ("내 팔레트에 넣기", self._pt_to_palette)):
            ttk.Button(side, text=txt, command=cmd).pack(fill=tk.X, padx=10, pady=3)
        tk.Label(side, text="화면 색은 모니터에 따라 조금 달라 보입니다.\n"
                            "비교 숫자는 공식 L·a·b 값으로 계산합니다.",
                 bg='#f4f6fa', fg='#777', justify=tk.LEFT, font=('맑은 고딕', 9),
                 wraplength=240).pack(side=tk.BOTTOM, fill=tk.X, padx=10, pady=10)
        self.pt_items = []
        self.pt_sel = None
        self.pt_hits = None
        self.after(200, self._pt_fill)

    def _pt_wheel(self, e):
        try:
            if str(self._notebook.select()) != str(self._notebook.tabs()[2]):
                return
            self.pt_canvas.yview_scroll(int(-e.delta / 120) * 3, 'units')
        except Exception:
            pass

    def _pt_current_colors(self):
        decks = pantone_decks()
        v = self.pt_deck_var.get()
        out = []
        for d in decks:
            if v == '모든 팬덱' or v.startswith(d['ko'] + '  ('):
                out += [(c, d) for c in d['colors']]
        return out

    def _pt_fill(self, items=None, info=None):
        if items is None:
            q = self.pt_q.get().strip().lower().replace('pantone', '').replace('®', '').strip()
            items = self._pt_current_colors()
            if q:
                items = [(c, d) for c, d in items if q in c[0].lower()]
            self.pt_hits = None
            self.pt_cmp = None
        self.pt_items = items
        if info is None:
            info = f"{len(items)}색"
            if items:
                d0 = items[0][1]
                if all(d is d0 for _, d in items):
                    info += f"  ·  {d0['name']}  판 {d0['version']} ({d0['date']})"
        self.pt_info.set(info)
        self._pt_layout()

    def _pt_layout(self):
        c = self.pt_canvas
        c.delete('all')
        W = max(200, c.winfo_width())
        cols = max(1, (W - self.SW_GAP) // (self.SW_W + self.SW_GAP))
        self._pt_tags = {}
        for i, (col, d) in enumerate(self.pt_items):
            r, k = divmod(i, cols)
            x = self.SW_GAP + k * (self.SW_W + self.SW_GAP)
            y = self.SW_GAP + r * (self.SW_H + 22 + self.SW_GAP)
            rgb = '#%02x%02x%02x' % lab_to_rgb(col[1], col[2], col[3])
            tag = f"s{i}"
            c.create_rectangle(x, y, x + self.SW_W, y + self.SW_H, fill=rgb,
                               outline='#1e6fd9' if self.pt_sel is col else '#d0d0d0',
                               width=3 if self.pt_sel is col else 1, tags=(tag,))
            label = col[0].replace('PANTONE® ', '').replace('PANTONE ', '')
            c.create_text(x + self.SW_W / 2, y + self.SW_H + 10, text=label[:16],
                          font=('맑은 고딕', 8), tags=(tag,))
            if self.pt_hits and i < len(self.pt_hits):
                c.create_text(x + 6, y + 10, anchor='w', text=f"ΔE {self.pt_hits[i]:.2f}",
                              font=('맑은 고딕', 8, 'bold'),
                              fill='#000' if col[1] > 55 else '#fff', tags=(tag,))
            c.tag_bind(tag, '<Button-1>', lambda e, i=i: self._pt_pick(i))
            c.tag_bind(tag, '<Double-1>', lambda e, i=i: self._pt_full(i))   # Ver 0.91: 두 번 누르면 화면 가득
        rows = (len(self.pt_items) + cols - 1) // cols
        c.configure(scrollregion=(0, 0, W, self.SW_GAP + rows * (self.SW_H + 22 + self.SW_GAP)))

    def _pt_pick(self, i):
        col, d = self.pt_items[i]
        self.pt_sel = col
        rgb = '#%02x%02x%02x' % lab_to_rgb(col[1], col[2], col[3])
        self.pt_big.delete('all')
        cmp_ = getattr(self, 'pt_cmp', None)
        txt = f"{col[0]}\n팬덱: {d['ko']}\nL* {col[1]:.2f}   a* {col[2]:.2f}   b* {col[3]:.2f}\n화면 색 {rgb.upper()}"
        if cmp_ and self.pt_hits is not None:
            # 비교 썸네일: 왼쪽 내가 잰 색 | 오른쪽 팬톤 색
            mine = '#%02x%02x%02x' % lab_to_rgb(*cmp_[1])
            self.pt_big.create_rectangle(0, 0, 121, 152, fill=mine, outline='')
            self.pt_big.create_rectangle(121, 0, 242, 152, fill=rgb, outline='')
            for x, t, L in ((60, '내가 잰 색', cmp_[1][0]), (181, '팬톤', col[1])):
                self.pt_big.create_text(x, 14, text=t, font=('맑은 고딕', 9, 'bold'),
                                        fill='#000' if L > 55 else '#fff')
            dE = de2000(*cmp_[1], col[1], col[2], col[3])
            feel = ("눈으로 거의 같음" if dE <= 1 else "자세히 보면 다름" if dE <= 2
                    else "차이가 보임" if dE <= 5 else "다른 색")
            txt = (f"ΔE2000 {dE:.2f}  ({feel})\n" + txt +
                   f"\n\n내가 잰 색({cmp_[0]}): L* {cmp_[1][0]:.2f}  a* {cmp_[1][1]:.2f}  b* {cmp_[1][2]:.2f}")
        else:
            self.pt_big.create_rectangle(0, 0, 242, 152, fill=rgb, outline='')
        self.pt_sel_var.set(txt)
        self._pt_layout()

    def _pt_full(self, i=None):
        """Ver 0.91: 팬톤색을 화면 가득 띄움. 한 번 누르면 글자 숨기기/보이기, 두 번 누르거나 Esc·[✕ 닫기]로 닫기, ←·→ 로 이웃 색."""
        items = self.pt_items or []
        if i is None:
            i = next((k for k, (c, _) in enumerate(items) if c is self.pt_sel), None)
        if i is None or not (0 <= i < len(items)):
            messagebox.showinfo("팬톤 색 보기", "먼저 색 칸을 누르십시오.")
            return
        top = tk.Toplevel(self)
        top.geometry(f"{self.winfo_screenwidth()}x{self.winfo_screenheight()}+0+0")
        try:
            top.attributes('-fullscreen', True)
        except Exception:
            pass
        top.configure(cursor='hand2')
        st = {'i': i, 'show': True}
        cv = tk.Canvas(top, highlightthickness=0); cv.pack(fill=tk.BOTH, expand=True)

        def draw():
            col, d = items[st['i']]
            rgb = '#%02x%02x%02x' % lab_to_rgb(col[1], col[2], col[3])
            cv.delete('all'); cv.configure(bg=rgb)
            if st['show']:
                fg = '#111' if col[1] > 60 else '#fff'
                W, H = cv.winfo_width(), cv.winfo_height()
                cv.create_text(24, H - 24, anchor='sw', fill=fg, font=('맑은 고딕', 13),
                               text=f"{col[0]}   ({st['i'] + 1}/{len(items)})\n{d['ko']} · L {col[1]:.1f}  a {col[2]:.1f}  b {col[3]:.1f}\n"
                                    "한 번 누르면 글자 숨기기 · 두 번 누르거나 Esc·[✕ 닫기]로 닫기 · ←·→ 이웃 색 · 화면 색은 모니터에 따라 조금 다릅니다")
                cv.create_text(W - 24, 24, anchor='ne', fill=fg, font=('맑은 고딕', 14, 'bold'), text="✕ 닫기", tags=('x',))
                cv.tag_bind('x', '<Button-1>', lambda e: top.destroy())

        def tog(e=None):
            st['show'] = not st['show']; draw()

        def mv(k):
            st['i'] = (st['i'] + k) % len(items); draw()
        cv.bind('<Configure>', lambda e: draw())
        cv.bind('<Button-1>', lambda e: top.after(250, lambda: top.winfo_exists() and not st.get('dbl') and tog()) if not cv.find_withtag('current') or 'x' not in cv.gettags('current') else None)
        cv.bind('<Double-1>', lambda e: (st.update(dbl=True), top.destroy()))
        top.bind('<Escape>', lambda e: top.destroy())
        top.bind('<Left>', lambda e: mv(-1)); top.bind('<Right>', lambda e: mv(1))
        top.focus_force()
        draw()

    def _pt_put(self, side):
        if not self.pt_sel:
            messagebox.showinfo("팬톤 색 보기", "먼저 색 칸을 누르십시오.")
            return
        col = self.pt_sel
        self.state_data[side]['measurements'].append((col[1], col[2], col[3]))
        self._update_panel(side)
        self._set_status(f"{'기준색' if side == 'ref' else '비교색'}에 {col[0]} 을(를) 넣었습니다")

    def _pt_to_palette(self):
        if not self.pt_sel:
            messagebox.showinfo("팬톤 색 보기", "먼저 색 칸을 누르십시오.")
            return
        name = self._current_palette_name() if hasattr(self, 'palettes_tab_selector_var') else None
        if not name or name not in self.palettes:
            messagebox.showwarning("내 팔레트", "[내 팔레트] 탭에서 팔레트를 먼저 만들거나 고르십시오.")
            return
        col = self.pt_sel
        self.palettes[name]['entries'].append({'name': col[0], 'lab': (col[1], col[2], col[3])})
        self._save_palettes()
        try:
            self._refresh_palette_entries()
        except Exception:
            pass
        self._set_status(f"'{name}' 팔레트에 {col[0]} 을(를) 넣었습니다")

    def _pt_nearest(self, side):
        ms = self.state_data[side]['measurements']
        if not ms:
            messagebox.showinfo("팬톤 색 보기",
                                f"{'기준색' if side == 'ref' else '비교색'}을 먼저 재거나 넣으십시오.")
            return
        L, a, b = (sum(m[i] for m in ms) / len(ms) for i in range(3))
        items = self._pt_current_colors()
        scored = sorted(((de2000(L, a, b, c[1], c[2], c[3]), c, d) for c, d in items), key=lambda x: x[0])[:40]
        self.pt_hits = [x[0] for x in scored]
        self.pt_cmp = ('기준색' if side == 'ref' else '비교색', (L, a, b))
        self._pt_fill([(c, d) for _, c, d in scored],
                      info=f"{'기준색' if side == 'ref' else '비교색'}(L {L:.1f}, a {a:.1f}, b {b:.1f})과 가까운 순서 40색  ·  "
                           f"ΔE2000 1 이하면 눈으로 거의 같음")
        if scored:
            self._pt_pick(0)

    def _tab_preview(self, nb):
        frame = ttk.Frame(nb, padding=10)
        nb.add(frame, text="실시간 화면")

        ctrl = ttk.Frame(frame)
        ctrl.pack(fill=tk.X, pady=(0, 8))

        self.preview_running = False
        self.preview_btn = ttk.Button(ctrl, text="▶ 실시간 화면 시작",
                                      command=self._toggle_live_preview)
        self.preview_btn.pack(side=tk.LEFT, padx=4)

        ttk.Button(ctrl, text="멈춤",
                   command=self._stop_live_preview).pack(side=tk.LEFT, padx=4)
        ttk.Button(ctrl, text="실시간 화면 사진 저장...",
                   command=self._preview_save).pack(side=tk.LEFT, padx=4)

        self.preview_interval_var = tk.StringVar(value="350")
        self.preview_fps = tk.StringVar(value="")
        ttk.Label(ctrl, textvariable=self.preview_fps).pack(side=tk.LEFT, padx=(16, 0))
        tk.Label(ctrl, text="이 칸을 열면 저절로 켜지고, 다른 칸으로 가면 저절로 꺼집니다(기계 화면도 원래대로).",
                 fg='#555', font=('맑은 고딕', 9)).pack(side=tk.LEFT, padx=(16, 0))

        preview_frame = ttk.LabelFrame(frame, text="기계 카메라로 보는 자리 (가운데 + 가 측정되는 곳)")
        preview_frame.pack(fill=tk.BOTH, expand=True)
        body = tk.Frame(preview_frame); body.pack(fill=tk.BOTH, expand=True)
        self.preview_canvas = tk.Canvas(body, width=640, height=480, bg='black')
        self.preview_canvas.pack(side=tk.LEFT, padx=4, pady=4)
        side = tk.Frame(body); side.pack(side=tk.LEFT, fill=tk.Y, padx=(10, 4), pady=4)
        tk.Label(side, text="+ 자리 색 (카메라로 본 대략의 색)", font=('맑은 고딕', 11, 'bold'),
                 fg='#1e3a5f').pack(anchor='w')
        self.preview_chip = tk.Canvas(side, width=220, height=120, bg='#ddd', highlightthickness=1,
                                      highlightbackground='#888')
        self.preview_chip.pack(anchor='w', pady=(6, 6))
        self.preview_info = tk.StringVar(value="-")
        tk.Label(side, textvariable=self.preview_info, justify=tk.LEFT, wraplength=260,
                 font=('맑은 고딕', 10)).pack(anchor='w')
        tk.Label(side, text="카메라 색은 조명·화면 때문에 대략입니다.\n정확한 색은 [컬러 찾기·비교]에서 측정하십시오.\n"
                            "+ 를 재려는 자리에 맞춘 뒤 측정하면 됩니다.",
                 justify=tk.LEFT, fg='#777', font=('맑은 고딕', 9)).pack(anchor='w', pady=(10, 0))
        self.preview_canvas.create_text(320, 240, text="실시간 화면이 꺼져 있습니다",
                                        fill="#666", font=("Segoe UI", 12))

        self.preview_log = tk.Text(frame, height=6, font=("Consolas", 9),
                                   state=tk.DISABLED, wrap=tk.NONE)
        self.preview_log.pack(fill=tk.X, pady=(8, 0))

    def _preview_print(self, text):
        self.preview_log.config(state=tk.NORMAL)
        self.preview_log.insert(tk.END, text + "\n")
        self.preview_log.see(tk.END)
        self.preview_log.config(state=tk.DISABLED)

    def _toggle_live_preview(self):
        if self.preview_running:
            self._stop_live_preview()
        else:
            self._start_live_preview()

    def _start_live_preview(self):
        if not self.connected:
            messagebox.showerror("오류", "연결되어 있지 않습니다")
            return
        if not HAS_PIL:
            messagebox.showerror("오류", "Pillow(그림 부품)가 없습니다")
            return

        fn = getattr(rm, "StartPreview", None)
        ok, val = try_call(fn)
        if not ok:
            self._preview_print(f"StartPreview: 오류 {val}")
            return

        self.preview_running = True
        self.preview_btn.config(text="⏹ 실시간 화면 멈춤")
        self._preview_print("실시간 화면을 시작했습니다.")
        self._preview_tick()

    def _stop_live_preview(self):
        self.preview_running = False
        if self.preview_after_id:
            try:
                self.after_cancel(self.preview_after_id)
            except Exception:
                pass
            self.preview_after_id = None

        fn = getattr(rm, "StopPreview", None)
        try_call(fn)
        try:
            self.preview_btn.config(text="▶ 실시간 화면 시작")
            self.preview_canvas.delete("all")
            self.preview_canvas.create_text(320, 240,
                                            text="실시간 화면을 멈췄습니다",
                                            fill="#666", font=("Segoe UI", 12))
        except Exception:
            pass
        self._preview_print("실시간 화면을 멈췄습니다.")

    def _preview_tick(self):
        """Ver 0.31: 받기는 뒤에서(화면이 멈추지 않게), 그리기와 + 자리 색은 여기서."""
        if not self.preview_running:
            return
        if getattr(self, '_pv_busy', False):
            self.preview_after_id = self.after(100, self._preview_tick)
            return
        self._pv_busy = True

        def worker():
            fn = getattr(rm, "GetPreview", None)
            ok, data = try_call(fn)
            self.after(0, lambda: self._preview_draw(ok, data))
        threading.Thread(target=worker, daemon=True).start()

    def _preview_draw(self, ok, data):
        self._pv_busy = False
        try:
            interval = max(150, int(self.preview_interval_var.get()))
        except Exception:
            interval = 350
        if ok and data and len(data) > 4:
            try:
                width = int.from_bytes(data[0:2], 'big')
                height = int.from_bytes(data[2:4], 'big')
                pixels = bytes(data[4:])
                expected = width * height * 2
                if width and height and len(pixels) >= expected:
                    raw = bytearray(width * height * 3)
                    j = 0
                    for i in range(0, expected, 2):
                        v = (pixels[i] << 8) | pixels[i + 1]
                        raw[j] = ((v >> 11) & 31) * 255 // 31
                        raw[j + 1] = ((v >> 5) & 63) * 255 // 63
                        raw[j + 2] = (v & 31) * 255 // 31
                        j += 3
                    img = Image.frombytes("RGB", (width, height), bytes(raw))
                    cw, ch = 640, 480
                    sc = min(cw / width, ch / height)
                    big = img.resize((max(1, int(width * sc)), max(1, int(height * sc))), Image.NEAREST)
                    photo = ImageTk.PhotoImage(big)
                    cv = self.preview_canvas
                    cv.delete("all")
                    cv.create_image(cw // 2, ch // 2, image=photo)
                    cv.image = photo
                    # 가운데 + 표시와 그 자리 색(가운데 9x9 평균)
                    cx, cy = cw // 2, ch // 2
                    for col, wdt in (('black', 5), ('white', 2)):
                        cv.create_line(cx - 26, cy, cx - 6, cy, fill=col, width=wdt)
                        cv.create_line(cx + 6, cy, cx + 26, cy, fill=col, width=wdt)
                        cv.create_line(cx, cy - 26, cx, cy - 6, fill=col, width=wdt)
                        cv.create_line(cx, cy + 6, cx, cy + 26, fill=col, width=wdt)
                    mx, my = width // 2, height // 2
                    box = img.crop((max(0, mx - 4), max(0, my - 4), min(width, mx + 5), min(height, my + 5)))
                    px = list(box.getdata())
                    r, g, b = (sum(p[k] for p in px) // len(px) for k in range(3))
                    self.preview_chip.config(bg='#%02x%02x%02x' % (r, g, b))
                    txt = f"RGB {r}, {g}, {b}"
                    try:
                        L, A, B = srgb_to_lab(r, g, b)
                        txt += f"\nLab 대략 {L:.0f}, {A:.0f}, {B:.0f}"
                        hit = self._nearest_pantone(L, A, B)
                        if hit:
                            dE, c, d = hit[0]
                            txt += f"\n가까운 팬톤(대략): {c[0]}\n({d['ko']}, ΔE {dE:.1f})"
                    except Exception:
                        pass
                    self.preview_info.set(txt)
                    n = getattr(self, '_pv_n', 0) + 1
                    self._pv_n = n
                    t0 = getattr(self, '_pv_t0', None) or time.time()
                    self._pv_t0 = t0
                    if n % 5 == 0:
                        self.preview_fps.set(f"1초에 {n / max(0.1, time.time() - t0):.1f}장 · {width}×{height}")
            except Exception as e:
                self._preview_print(f"그리기 오류: {e}")
        elif not ok:
            self._preview_print(f"GetPreview: {data}")
        if self.preview_running:
            self.preview_after_id = self.after(interval, self._preview_tick)

    def _preview_save(self):
        target = filedialog.asksaveasfilename(
            title="SavePreview", initialfile="preview.bmp",
            defaultextension=".bmp")

        if not target:
            return

        def worker():
            fn = getattr(rm, "SavePreview", None)
            ok, val = try_call(fn, target)
            self.after(0, lambda: self._preview_print(
                f"SavePreview: " + ("OK" if ok else f"오류 {val}")))

        threading.Thread(target=worker, daemon=True).start()

    # ======================================================================
    #  ВКЛАДКА 9. КОНСОЛЬ
    # ======================================================================

    def _tab_console(self, nb):
        frame = ttk.Frame(nb, padding=10)
        nb.add(frame, text="콘솔")

        unlock = ttk.LabelFrame(frame, text="Unlock Extended Commands")
        unlock.pack(fill=tk.X, pady=(0, 8))

        ttk.Label(unlock, text="비밀번호:").grid(row=0, column=0, padx=4, pady=4, sticky='w')
        self.unlock_pass_var = tk.StringVar(value=DEFAULT_UNLOCK_PASSWORD)
        ttk.Entry(unlock, textvariable=self.unlock_pass_var, width=30).grid(
            row=0, column=1, padx=4, pady=4, sticky='we')
        ttk.Button(unlock, text="Unlock",
                   command=self._on_unlock).grid(row=0, column=2, padx=4, pady=4)

        gen = ttk.LabelFrame(frame, text="GenericCmd")
        gen.pack(fill=tk.X, pady=(0, 8))

        self.preset_commands = {
            "SetSerialNum": {
                "cmd": "0x032a", "v1": "0x00001d7e", "v2": "0x000005de",
                "v3": "0", "v4": "0", "v5": "0", "v6": "0", "string": "0",
            },
            "BackupCalibData (text)": {
                "cmd": "0x0167", "v1": "0x00bc614e", "v2": "0x00001fa9",
                "v3": "0x0000", "v4": "0", "v5": "0", "v6": "0", "string": "",
            },
            "BackupCalibData (binary)": {
                "cmd": "0x0167", "v1": "0x00bc614e", "v2": "0x00001fa9",
                "v3": "0x1d7e", "v4": "0", "v5": "0", "v6": "0", "string": "",
            },
            "GetMultiColorCmd": {
                "cmd": "0x7823", "v1": "0", "v2": "0", "v3": "0",
                "v4": "0", "v5": "0", "v6": "0", "string": "",
            },
        }

        ttk.Label(gen, text="명령:").grid(row=0, column=0, padx=4, pady=4, sticky='w')
        self.gen_cmd_var = tk.StringVar(value="")
        self.gen_cmd_combo = ttk.Combobox(gen, textvariable=self.gen_cmd_var,
                                          values=list(self.preset_commands.keys()),
                                          width=30)
        self.gen_cmd_combo.grid(row=0, column=1, padx=4, pady=4, sticky='we')
        self.gen_cmd_combo.bind('<<ComboboxSelected>>', self._on_preset_selected)

        params = ['v1', 'v2', 'v3', 'v4', 'v5', 'v6']
        self.gen_param_vars = {}
        for i, p in enumerate(params):
            ttk.Label(gen, text=f"{p}:").grid(row=1, column=i*2, padx=2, pady=2, sticky='e')
            var = tk.StringVar(value="0")
            self.gen_param_vars[p] = var
            ttk.Entry(gen, textvariable=var, width=12).grid(
                row=1, column=i*2+1, padx=2, pady=2)

        ttk.Label(gen, text="String:").grid(row=2, column=0, padx=4, pady=4, sticky='w')
        self.gen_string_var = tk.StringVar(value="")
        ttk.Entry(gen, textvariable=self.gen_string_var, width=50).grid(
            row=2, column=1, columnspan=5, padx=4, pady=4, sticky='we')

        ttk.Button(gen, text="GenericCmd 보내기",
                   command=self._console_generic).grid(row=3, column=1,
                                                       padx=4, pady=4, sticky='w')

        self.console_log = tk.Text(frame, height=20, font=("Consolas", 10),
                                   state=tk.DISABLED, wrap=tk.NONE)
        self.console_log.pack(fill=tk.BOTH, expand=True)

    def _on_preset_selected(self, event=None):
        name = self.gen_cmd_var.get()
        if name in self.preset_commands:
            preset = self.preset_commands[name]
            self.gen_cmd_var.set(preset['cmd'])
            for p in ['v1', 'v2', 'v3', 'v4', 'v5', 'v6']:
                self.gen_param_vars[p].set(preset.get(p, '0'))
            self.gen_string_var.set(preset.get('string', ''))

    def _console_print(self, text):
        self.console_log.config(state=tk.NORMAL)
        self.console_log.insert(tk.END, text + "\n")
        self.console_log.see(tk.END)
        self.console_log.config(state=tk.DISABLED)

    def _on_unlock(self):
        password = self.unlock_pass_var.get().strip()
        if not password:
            messagebox.showwarning("비밀번호", "비밀번호 입력")
            return

        def worker():
            fn = getattr(rm, "UnlockExtendedCommands", None)
            ok, val = try_call(fn, password)
            if ok:
                self.after(0, lambda: self._console_print(
                    f"UnlockExtendedCommands -> OK"))
                self.after(0, lambda: self._set_status(
                    "확장 명령 잠금 해제됨"))
            else:
                self.after(0, lambda: self._console_print(
                    f"UnlockExtendedCommands -> 오류: {val}"))

        threading.Thread(target=worker, daemon=True).start()

    def _console_generic(self):
        cmd_str = self.gen_cmd_var.get().strip()
        if not cmd_str:
            return

        try:
            cmd = int(cmd_str, 0)
        except Exception:
            self._console_print(f"명령 형식이 틀렸습니다: {cmd_str}")
            return

        params = []
        for p in ['v1', 'v2', 'v3', 'v4', 'v5', 'v6']:
            try:
                params.append(int(self.gen_param_vars[p].get(), 0))
            except Exception:
                self._console_print(f"형식이 틀렸습니다 {p}")
                return

        string = self.gen_string_var.get()

        def worker():
            fn = getattr(rm, "GenericCmd", None)
            if fn is None:
                self.after(0, lambda: self._console_print("GenericCmd 없음"))
                return
            ok, val = try_call(fn, cmd, params[0], params[1], params[2],
                               params[3], params[4], params[5], string)
            if ok:
                self.after(0, lambda: self._console_print(
                    f"GenericCmd(0x{cmd:04x}, {params}, {string!r}) -> OK"))
            else:
                self.after(0, lambda: self._console_print(
                    f"GenericCmd(0x{cmd:04x}) -> 오류: {val}"))

        threading.Thread(target=worker, daemon=True).start()

    # ======================================================================
    #  ПОДКЛЮЧЕНИЕ И СЛУЖЕБНЫЕ
    # ======================================================================

    def _connect_async(self):
        if self.busy:
            return
        self._set_busy(True, "RM200 에 연결하는 중...")

        def worker():
            try:
                safe_command(rm.Connect)
                fw = None
                try:
                    fw = safe_command(rm.GetFWVersion)
                except Exception:
                    try:
                        ok, fw = try_call(getattr(rm, "GetFWInfo", None))
                    except Exception:
                        pass
                sn = None
                try:
                    sn = safe_command(rm.GetSerialNum)
                except Exception:
                    pass
                cnt = safe_command(rm.GetNumberOfEntries)
                dev_time = None
                for fname in ("GetTimeString", "GetTime", "GetDateTime", "GetRTCTime"):
                    fn = getattr(rm, fname, None)
                    if fn is not None:
                        try:
                            dev_time = safe_command(fn)
                            break
                        except Exception:
                            pass
                self.after(0, lambda: self._on_connect_ok(fw, sn, cnt, dev_time))
            except Exception as e:
                self.after(0, lambda e=e: self._on_connect_fail(e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_connect_ok(self, fw, sn, cnt, dev_time):
        self.connected = True
        if not self._xs_checked:
            self._xs_checked = True
            self.after(1500, self._xs_check)
        self._led_state = 'ok'
        self._hb_fail = 0
        self._hb_n = 0
        self.device_info = {'fw': fw, 'sn': sn, 'count': cnt, 'dev_time': dev_time}
        self._set_busy(False)
        self._update_status_bar()
        self._refresh_file_info_async()

    def _on_connect_fail(self, e):
        self.connected = False
        self._led_state = 'off'
        self._set_busy(False)
        self._set_status(f"연결 안 됨: {e}")
        if self._is_driver_err(e):
            self._driver_offer()
            return
        messagebox.showerror(
            "연결 오류",
            f"RM200 에 연결하지 못했습니다:\n{e}\n\n"
            "USB 연결과 기계 전원을 확인한 뒤 [RM200 다시 연결]을 누르십시오.\n처음이면 USB 드라이버(WinUSB)를 바꿔야 합니다(설명서 2번)."
        )

    def _refresh_file_info_async(self):
        if not self.connected:
            return

        def worker():
            try:
                data = safe_command(rm.FetchFile, "MeasDataV05.dat")
                records = parse_measdata(data)
                self._known_keys = {(r.get('counter'), r.get('datetime'),
                                     tuple(round(x, 3) for x in r['sample_lab'])) for r in records}
                newest = newest_record(records)
                self.after(0, lambda: self._on_file_info(newest, records, None))
            except Exception as e:
                self.after(0, lambda e=e: self._on_file_info(None, None, e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_file_info(self, newest, records, error):
        if error:
            self._update_status_bar(extra=f"기록 파일 읽기 오류 ({error})")
            return
        if newest is None:
            self._update_status_bar(extra="기록 파일: 측정값 없음")
            return
        age = record_age_seconds(newest)
        extra = f"파일의 마지막 측정: {newest['datetime']} ({format_age(age)})"
        self._update_status_bar(extra=extra)

    def _menu_reconnect(self):
        def worker():
            ok = self._reconnect_device()
            self.after(0, lambda: self._update_status_bar(
                extra=("다시 연결 성공" if ok else "다시 연결 실패")))
        threading.Thread(target=worker, daemon=True).start()

    def _menu_reboot(self):
        def worker():
            ok = self._reboot_device()
            self.after(0, lambda: self._update_status_bar(
                extra=("reboot OK" if ok else "reboot FAIL")))
        threading.Thread(target=worker, daemon=True).start()

    def _menu_save_dump(self):
        if not self.connected:
            messagebox.showerror("오류", "연결되어 있지 않습니다")
            return
        target = filedialog.asksaveasfilename(
            title="측정 기록 파일 저장", initialfile="MeasDataV05.dat")
        if not target:
            return

        def worker():
            try:
                data = safe_command(rm.FetchFile, "MeasDataV05.dat")
                with open(target, 'wb') as f:
                    f.write(data)
                self.after(0, lambda: self._set_status(
                    f"{len(data)} 바이트를 {target} 에 저장했습니다"))
            except Exception as e:
                self.after(0, lambda e=e: messagebox.showerror("오류", str(e)))

        threading.Thread(target=worker, daemon=True).start()

    def _menu_screenshot(self):
        self._tab_go('기계 화면')
        self._on_screen_screenshot()

    def _menu_temperature(self):
        ok, val = try_call(getattr(rm, "MeasureTemperature", None))
        messagebox.showinfo("온도",
                            f"{val!r}" if ok else f"오류: {val}")

    def _menu_about(self):
        messagebox.showinfo(
            "프로그램 정보",
            "RM200 Color Advisor\n\n"
            "기준색과 비교색 측정, ΔE 색 차이, CMYK 보정 제안, 내 팔레트,\n"
            "기계 정보, 파일 받기, 팬덱 켜고 끄기, 교정 상태,\n"
            "기계 화면과 실시간 화면 보기.\n\n기계를 망가뜨릴 수 있는 쓰기·지우기 명령은 막혀 있습니다.\n\n"
            "원작: slowsky-netizen/Rm200 (MIT), 통신: rm200lib (Richard Burton, AGPL-3.0). 한국어판: 대표님 프로젝트."
        )

    def _reconnect_device(self):
        print("[RECONNECT] Disconnect + Connect...")
        try:
            rm.Disconnect()
        except Exception:
            pass
        time.sleep(1.0)

        for attempt in range(1, RECONNECT_MAX + 1):
            try:
                rm.Connect()
                print(f"[다시 연결] 성공 ({attempt}번째).")
                try:
                    self.device_info['count'] = safe_command(rm.GetNumberOfEntries)
                except Exception:
                    pass
                self.connected = True
                return True
            except Exception as e:
                print(f"[다시 연결] {attempt}번째 시도: {e}")
                time.sleep(RECONNECT_DELAY)

        self.connected = False
        print("[다시 연결] 실패.")
        return False

    def _reboot_device(self):
        reboot_fn = getattr(rm, "Reboot", None)
        if reboot_fn is None:
            print("[재부팅] 기능 없음.")
            return False

        print("[재부팅] 명령을 보냅니다...")
        ok, exc = _call_with_timeout(reboot_fn, REBOOT_TIMEOUT)
        if not ok:
            print(f"[재부팅] 실패: {exc}")
            return False

        for attempt in range(1, RECONNECT_MAX + 1):
            time.sleep(RECONNECT_DELAY)
            try:
                rm.Connect()
                print(f"[재부팅] 다시 연결 성공 ({attempt}번째).")
                try:
                    self.device_info['count'] = safe_command(rm.GetNumberOfEntries)
                except Exception:
                    pass
                self.connected = True
                return True
            except Exception as e:
                print(f"[재부팅] {attempt}번째 시도: {e}")

        self.connected = False
        print("[재부팅] 다시 켠 뒤 연결하지 못했습니다.")
        return False

    # ======================================================================
    #  ИЗМЕРЕНИЕ / СРАВНЕНИЕ
    # ======================================================================

    # ---- Ver 0.16: 측정 (교정 확인, 단계·초 표시, 취소, 진행 기록) ----
    def _meas_log(self, msg):
        try:
            path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(PALETTES_FILE))),
                                "측정_진행기록.txt")
            with open(path, 'a', encoding='utf-8') as f:
                f.write(dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S ') + msg + "\n")
        except Exception:
            pass

    def _meas_stage(self, token, text):
        if token != self._meas_token:
            return
        self._meas_text = text
        self._meas_log(f"  {time.time() - self._meas_t0:5.1f}초  {text}")

    def _meas_tick(self, token):
        if token != self._meas_token or not self.busy:
            return
        side = self._meas_side
        sw = self.widgets[side]['swatch']
        sw.delete('all')
        W = max(300, sw.winfo_width()); H = max(120, sw.winfo_height())
        el = time.time() - self._meas_t0
        sw.create_rectangle(0, 0, W, H, fill='#fff8e1', outline='')
        sw.create_text(W / 2, H / 2 - 22, text=self._meas_text, fill='#e65100',
                       font=('맑은 고딕', 13, 'bold'), width=W - 30)
        sw.create_text(W / 2, H / 2 + 18, text=f"{el:.0f}초 지남", fill='#555',
                       font=('맑은 고딕', 12))
        sw.create_text(W / 2, H - 16, text="기계 단추는 누르지 마십시오 · 보통 15~25초 · [측정 취소]로 멈춤",
                       fill='#888', font=('맑은 고딕', 9))
        self.after(500, lambda: self._meas_tick(token))

    def _meas_end(self, token):
        """측정이 끝나거나 취소되면 단추를 원래대로."""
        if token != self._meas_token:
            return False
        self._meas_token += 1
        for sd in ('ref', 'smp'):
            try:
                self.widgets[sd]['measure_btn'].config(text="측정", command=lambda s=sd: self._on_measure(s))
            except Exception:
                pass
        self._set_busy(False)
        return True

    def _on_measure_cancel(self):
        side = getattr(self, '_meas_side', 'smp')
        self._meas_log("  사용자가 측정 취소")
        self._meas_end(self._meas_token)
        self._update_panel(side)
        self._set_status("측정을 취소했습니다")

    def _on_measure(self, side):
        if not self.connected:
            messagebox.showerror("오류", "RM200 과 연결되어 있지 않습니다")
            return
        if self.busy:
            return
        self._meas_token = getattr(self, '_meas_token', 0) + 1
        token = self._meas_token
        self._meas_side = side
        self._meas_t0 = time.time()
        self._meas_text = "교정 상태 확인 중"
        self._set_busy(True, "측정 중입니다... RM200 을 측정할 곳에 대고 기다리십시오.")
        b = self.widgets[side]['measure_btn']
        b.config(state=tk.NORMAL, text="측정 취소", command=self._on_measure_cancel)
        self._meas_log(f"측정 시작 ({'기준색' if side == 'ref' else '비교색'})")
        self._meas_tick(token)

        def stage(t):
            self.after(0, lambda: self._meas_stage(token, t))

        def worker():
            try:
                # 1) 교정 확인
                try:
                    cs = safe_command(rm.GetCalibrationState)
                    left = safe_command(rm.GetTimeToCalibExpired)
                except Exception:
                    cs = left = None
                self._meas_log(f"  교정 상태 {cs!r}, 만료까지 {left!r}")
                left_ok = left is not None and 0 < left < 2 ** 31   # Ver 0.38: 큰 수 = 기한 지남
                if left == 0 or (left is not None and not left_ok) or (cs == 0 and not left_ok):
                    raise RuntimeError("CALIB")
                if token != self._meas_token:
                    return
                # 2) 이미 아는 기록(지난번 읽은 것) — 없으면 지금 한 번 읽음
                def rec_key(r):
                    return (r.get('counter'), r.get('datetime'), tuple(round(x, 3) for x in r['sample_lab']))
                before = getattr(self, '_known_keys', None)
                if before is None:
                    stage("기록 파일 확인 중")
                    try:
                        before = {rec_key(r) for r in parse_measdata(safe_command(rm.FetchFile, "MeasDataV05.dat"))}
                    except Exception:
                        before = None
                prev_count = safe_command(rm.GetNumberOfEntries) or 0
                stage("기계가 재는 중 (기계를 대고 움직이지 마십시오)")
                safe_command(rm.TriggerMeasurement, self.aperture)
                t_trig = time.time()
                scr_checked = False

                deadline = time.time() + self.timeout
                got = False
                time.sleep(2.5)   # Ver 0.33: 기계가 재는 동안은 묻지 않음(바쁜 기계에 물으면 USB 시간 초과)
                while time.time() < deadline:
                    if token != self._meas_token:
                        return
                    try:
                        cnt = safe_command(rm.GetNumberOfEntries)
                    except Exception:
                        cnt = None
                    if cnt is not None and cnt > prev_count:
                        got = True
                        break
                    if not scr_checked and time.time() - t_trig > 6:
                        scr_checked = True
                        try:
                            with rm.LOCK:
                                lcd = rm.GetLcdData()
                            if lcd_has_alert(lcd):
                                self._last_lcd = lcd
                                raise RuntimeError("SCREEN")
                        except RuntimeError:
                            raise
                        except Exception:
                            pass
                    time.sleep(1.0)
                if not got:
                    try:
                        cs = safe_command(rm.GetCalibrationState)
                    except Exception:
                        cs = None
                    raise RuntimeError("CALIB" if cs == 0 else "NOMEAS")
                stage("측정됨, 값 꺼내는 중")
                time.sleep(1.0)

                records = []
                fresh = []
                # Ver 0.34: 기계를 다시 켜지 않음(다시 켜면 0점을 다시 맞춰야 함).
                # 기계는 측정값을 파일에 바로 적지 않고 모아서 적으므로, 기다렸다 다시 읽고 → USB만 다시 붙여 읽음.
                # Ver 0.38: 실제 기계 기록 — 기다려도, USB를 다시 붙여도 파일에 적지 않음(다시 켤 때만 적음).
                # 그래서 한 번만 더 읽어 보고 바로 다음 단계로.
                waits = (0, 2)
                for attempt, wait in enumerate(waits):
                    if token != self._meas_token:
                        return
                    if wait == 'usb':
                        stage("값 꺼내는 중 (USB만 다시 붙임, 기계는 켜진 그대로)")
                        self._meas_log("  USB 다시 붙이기(기계 끄지 않음)")
                        with rm.LOCK:
                            self._reconnect_device()
                        time.sleep(0.5)
                    elif wait:
                        stage(f"기계가 값을 파일에 적기를 기다리는 중 ({attempt}번째)")
                        time.sleep(wait)
                    stage("기록 읽는 중")
                    data = safe_command(rm.FetchFile, "MeasDataV05.dat")
                    records = parse_measdata(data)
                    if before is not None:
                        fresh = [r for r in records if rec_key(r) not in before]
                    self._meas_log(f"  기록 읽기 {attempt + 1}번째: 전체 {len(records)}개, 새 것 {len(fresh)}개")
                    if fresh or before is None:
                        break
                if not fresh and before is not None:
                    self._meas_record_probe(cnt)
                    self._meas_before = (before, rec_key)
                    # Ver 0.38: 실제 기계 기록 — 기계를 다시 켜도 교정은 그대로였음(다시 켠 뒤 상태 1, 남은 3557초).
                    # 교정이 2분 넘게 남아 있으면 묻지 않고 다시 켜서 꺼냄. 다시 켠 뒤 교정이 풀리면 다음부터는 물음.
                    try:
                        cs0 = safe_command(rm.GetCalibrationState); left0 = safe_command(rm.GetTimeToCalibExpired)
                    except Exception:
                        cs0 = left0 = None
                    if self._reboot_ok_pref():   # Ver 0.39: 교정이 이미 지났어도 다시 켜서 꺼냄(잃을 것이 없음)
                        stage("값 꺼내는 중 (기계를 잠깐 다시 켭니다, 약 10초. 교정은 그대로)")
                        self._meas_log(f"  다시 켜서 꺼내기(교정 {left0}초 남음)")
                        if not self._reboot_device():
                            raise RuntimeError("기계를 다시 켠 뒤 연결하지 못했습니다. [RM200 다시 연결]을 누르십시오")
                        time.sleep(0.5)
                        records = parse_measdata(safe_command(rm.FetchFile, "MeasDataV05.dat"))
                        fresh = [r for r in records if rec_key(r) not in before]
                        try:
                            cs1 = safe_command(rm.GetCalibrationState); left1 = safe_command(rm.GetTimeToCalibExpired)
                        except Exception:
                            cs1 = left1 = None
                        self._meas_log(f"  다시 켠 뒤: 새 것 {len(fresh)}개, 교정 상태 {cs1!r}, 남은 {left1!r}")
                        was_ok = cs0 == 1 and left0 is not None and 0 < left0 < 2 ** 31
                        if not was_ok:
                            self._meas_after_calib = True   # 값을 넣은 뒤 0점 맞추기 창을 띄움
                        if was_ok and cs1 == 0 and not (left1 is not None and 0 < left1 < 2 ** 31):
                            self._reboot_ok_pref(False)   # 이 기계는 다시 켜면 교정이 풀림 → 다음부터 물음
                            self.after(0, lambda: self._set_status(
                                "기계를 다시 켜니 교정이 풀렸습니다. 다음부터는 다시 켜기 전에 묻겠습니다."))
                    if not fresh:
                        raise RuntimeError("NOTYET")
                if records:
                    self._known_keys = {rec_key(r) for r in records}
                try:
                    cs2 = safe_command(rm.GetCalibrationState)
                except Exception:
                    cs2 = None
                if cs2 == 0:
                    self.after(0, lambda: self._set_status(
                        "기계가 다시 켜진 뒤 교정을 원합니다. 다음 측정 전에 기계 화면에 따라 교정하십시오."))
                if not records:
                    raise RuntimeError("기록 파일에 쓸 수 있는 측정값이 없습니다")
                if fresh:
                    newest = sorted(fresh, key=lambda r: (r.get('counter') or 0, r['datetime']))[-1]
                    self._meas_log(f"  끝: {time.time() - self._meas_t0:.1f}초, L={newest['sample_lab'][0]:.2f}")
                    self.after(0, lambda: self._meas_end(token) and self._on_new_measure(side, newest))
                else:
                    self._meas_log("  새 기록을 찾지 못해 목록에서 고르게 함")
                    self.after(0, lambda: self._meas_end(token) and self._on_pick_records(side, records, None))
            except Exception as e:
                self._meas_log(f"  오류: {e}")
                self.after(0, lambda e=e: self._meas_fail(token, side, e))

        threading.Thread(target=worker, daemon=True).start()

    def _reboot_ok_pref(self, val=None):
        """Ver 0.38: '측정값 꺼낼 때 다시 켜도 교정이 그대로인 기계인가' (이 PC에 기억)."""
        path = os.path.join(os.path.dirname(os.path.abspath(PALETTES_FILE)), ".sync", "reboot_ok.txt")
        if val is None:
            try:
                with open(path, encoding='utf-8') as f:
                    return f.read().strip() != '0'
            except Exception:
                return True
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w', encoding='utf-8') as f:
                f.write('1' if val else '0')
        except Exception:
            pass

    def _meas_record_probe(self, cnt):
        """Ver 0.34: 파일 말고 기계 기록 명령(7820)으로 마지막 기록을 읽어 진행 기록에 남김(값 위치 배우기용, 읽기만)."""
        try:
            n = int(cnt or 0) - 1
            if n < 0:
                return
            with rm.LOCK:   # Ver 0.38: 0번이 가장 새 기록인지도 확인
                r0 = rm._lib.CommandData(b"\x78\x20" + (0).to_bytes(2, "big"))
            if r0 is not None:
                self._meas_log(f"  기계 기록 0번 앞부분 {bytes(r0)[:80].hex(' ')}")
            with rm.LOCK:
                raw = rm._lib.CommandData(b"\x78\x20" + n.to_bytes(2, "big"))
            if raw is None:
                self._meas_log("  기계 기록 읽기(7820): 대답 없음")
                return
            raw = bytes(raw)
            txt = raw[15:400].decode("utf-16le", "replace").replace("\x00", " | ")
            self._meas_log(f"  기계 기록 {n}번 (7820) 길이 {len(raw)}: 글자 {txt[:300]!r}")
            self._meas_log(f"  앞부분 {raw[:96].hex(' ')}")
        except Exception as ex:
            self._meas_log(f"  기계 기록 읽기 오류 {ex!r}")

    def _meas_reboot_fetch(self, side):
        """대표님이 [예]를 고른 때만: 기계를 다시 켜서 파일에 적게 한 뒤 목록에서 고르게 함."""
        self._set_busy(True, "기계를 다시 켜서 측정값을 꺼내는 중입니다(약 10초)...")

        def worker():
            err = None
            records = None
            try:
                self._meas_log("  대표님 선택: 기계 다시 켜서 꺼내기")
                if not self._reboot_device():
                    raise RuntimeError("기계를 다시 켠 뒤 연결하지 못했습니다")
                time.sleep(0.5)
                records = parse_measdata(safe_command(rm.FetchFile, "MeasDataV05.dat"))
            except Exception as ex:
                err = ex
            fresh = []
            try:
                before, rec_key = self._meas_before
                fresh = [r for r in (records or []) if rec_key(r) not in before]
                if records:
                    self._known_keys = {rec_key(r) for r in records}
            except Exception:
                pass
            if fresh and err is None:
                newest = sorted(fresh, key=lambda r: (r.get('counter') or 0, r['datetime']))[-1]
                self._meas_log(f"  다시 켠 뒤 꺼냄: L={newest['sample_lab'][0]:.2f}")
                self.after(0, lambda: self._on_new_measure(side, newest))
            else:
                self.after(0, lambda: self._on_pick_records(side, records, err))
        threading.Thread(target=worker, daemon=True).start()

    def _meas_fail(self, token, side, e):
        if not self._meas_end(token):
            return
        self._update_panel(side)
        if str(e) == "CALIB":
            self._set_status("기계가 교정을 원합니다")
            self._auto_calibrate(need=True)
            return
        if str(e) == "SCREEN":
            self._set_status("기계 화면에 경고가 떠 있어 측정하지 못했습니다")
            self._dev_alert = False
            self._set_dev_alert(True, getattr(self, '_last_lcd', None))
            return
        if str(e) == "NOTYET":
            self._set_status("기계가 측정값을 아직 파일에 적지 않았습니다")
            if messagebox.askyesno(
                    "측정값을 아직 꺼내지 못했습니다",
                    "기계는 측정은 했지만 값을 아직 파일에 적지 않았습니다.\n"
                    "(기계는 값을 모아 두었다가 한꺼번에 적습니다)\n\n"
                    "[예] 기계를 다시 켜서 지금 꺼냅니다. 다시 켜면 0점을 다시 맞춰야 할 수 있습니다.\n"
                    "[아니오] 기계를 그대로 둡니다. 다음 측정 때나 [가져오기]로 함께 꺼냅니다.",
                    parent=self):
                self._meas_reboot_fetch(side)
            return
        if str(e) == "NOMEAS":
            self._set_status("기계가 측정하지 않았습니다")
            messagebox.showwarning(
                "측정되지 않았습니다",
                f"{int(self.timeout)}초 동안 기계에 새 측정이 생기지 않았습니다.\n\n"
                "기계 화면을 확인하십시오.\n"
                "· 교정하라는 글이 떠 있으면 교정을 먼저 하십시오.\n"
                "· 다른 화면(메뉴 등)이 열려 있으면 처음 화면으로 돌아간 뒤 다시 [측정]을 누르십시오.")
            return
        self._on_pick_records(side, None, e)

    def _on_new_measure(self, side, rec):
        """방금 잰 값을 목록에서 고를 필요 없이 바로 색 칸에 넣음."""
        self._set_busy(False)
        if getattr(self, '_meas_after_calib', False):
            self._meas_after_calib = False
            self.after(800, lambda: self._auto_calibrate(need=True))
        self.state_data[side]['measurements'].append(rec['sample_lab'])
        self._update_panel(side)
        side_ko = "기준색" if side == 'ref' else "비교색"
        n = len(self.state_data[side]['measurements'])
        self._set_status(
            f"{side_ko}에 방금 잰 값을 넣었습니다  L={rec['sample_lab'][0]:.2f} "
            f"a={rec['sample_lab'][1]:.2f} b={rec['sample_lab'][2]:.2f}  (모두 {n}개, 평균으로 계산)")

    def _on_pick_records(self, side, records, error):
        self._set_busy(False)

        if error:
            self._set_status(f"측정 오류: {error}")
            messagebox.showerror("측정 오류", str(error))
            return

        newest = newest_record(records)
        if newest is not None:
            age = record_age_seconds(newest)
            if age is not None and age > MAX_AGE_SECONDS:
                self._set_status(
                    f"[!] 가장 최근 측정: {newest['datetime']} "
                    f"({format_age(age)})."
                )
            else:
                self._update_status_bar(
                    extra=f"파일의 마지막 측정: {newest['datetime']} "
                          f"({format_age(age)})"
                )

        chosen = self._show_pick_record_dialog(side, records)
        if chosen is None:
            self._set_status("측정값을 넣지 않았습니다")
            return

        self.state_data[side]['measurements'].append(chosen['sample_lab'])
        self._update_panel(side)
        side_ru = "기준색" if side == 'ref' else "비교색"
        n = len(self.state_data[side]['measurements'])
        self._set_status(
            f"{side_ru} 추가: {chosen['datetime']}  "
            f"L={chosen['sample_lab'][0]:.2f} "
            f"a={chosen['sample_lab'][1]:.2f} "
            f"b={chosen['sample_lab'][2]:.2f}  (모두 {n}개)"
        )

    def _show_pick_record_dialog(self, side, records):
        side_ru = "기준색" if side == 'ref' else "비교색"

        state = {'records': sorted(records,
                                   key=lambda r: (r['datetime'], r['counter']),
                                   reverse=True)}

        dlg = tk.Toplevel(self)
        dlg.title(f"측정값 고르기 ({side_ru})")
        dlg.transient(self)
        dlg.grab_set()
        dlg.geometry("900x600")
        dlg.minsize(720, 480)

        header_var = tk.StringVar()
        age_var    = tk.StringVar()
        status_var = tk.StringVar(value="")

        ttk.Label(dlg, textvariable=header_var, padding=(8, 8, 8, 2),
                  font=("Segoe UI", 9, "bold")).pack(anchor=tk.W)
        ttk.Label(dlg, textvariable=age_var, padding=(8, 0, 8, 2),
                  font=("Segoe UI", 9)).pack(anchor=tk.W)

        warn_text = ("방금 잰 값이 목록에 없으면 RM200 이 아직 "
                     "기록을 저장하지 않은 것입니다.\n아래 [새로 고침] 또는 "
                     "[다시 켜고 새로 고침]을 누르십시오.")
        ttk.Label(dlg, text=warn_text, foreground="#a00",
                  padding=(8, 4, 8, 8), wraplength=860,
                  justify=tk.LEFT).pack(anchor=tk.W)

        list_frame = ttk.Frame(dlg)
        list_frame.pack(fill=tk.BOTH, expand=True, padx=8, pady=4)

        scrollbar = ttk.Scrollbar(list_frame, orient=tk.VERTICAL)
        listbox = tk.Listbox(list_frame, font=("Consolas", 10), height=16,
                             yscrollcommand=scrollbar.set)
        scrollbar.config(command=listbox.yview)
        listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.RIGHT, fill=tk.Y)

        ttk.Label(dlg, textvariable=status_var, padding=(8, 0, 8, 0),
                  foreground="#555").pack(anchor=tk.W)

        result = {'rec': None}

        def update_header():
            total = len(state['records'])
            ram_count = self.device_info.get('count')
            header_var.set(
                f"기록 파일의 측정값: {total}개.  "
                f"기계 기억 개수: {ram_count}."
            )
            if state['records']:
                newest = state['records'][0]
                age = record_age_seconds(newest)
                age_var.set(f"가장 최근: {newest['datetime']} "
                            f"({format_age(age)}).")
            else:
                age_var.set("기록이 없습니다.")

        def rebuild_list():
            listbox.delete(0, tk.END)
            for r in state['records']:
                L, a, b = r['sample_lab']
                tag = " <-- Solid C" if r['id'] == VALID_ID else ""
                age = record_age_seconds(r)
                listbox.insert(
                    tk.END,
                    f"{r['datetime']} ({format_age(age):>11})  "
                    f"L={L:7.3f} a={a:7.3f} b={b:7.3f}"
                    f"  {r['name']!r:12}{tag}"
                )
            if state['records']:
                listbox.selection_set(0)

        update_header()
        rebuild_list()

        btns = ttk.Frame(dlg)
        btns.pack(fill=tk.X, padx=8, pady=8)

        btn_refresh = ttk.Button(btns, text="새로 고침",
                                 command=lambda: do_refresh(False))
        btn_refresh.pack(side=tk.LEFT, padx=3)
        btn_refresh_reboot = ttk.Button(btns, text="다시 켜고 새로 고침",
                                        command=lambda: do_refresh(True))
        btn_refresh_reboot.pack(side=tk.LEFT, padx=3)

        btn_cancel = ttk.Button(btns, text="취소", command=lambda: on_cancel())
        btn_cancel.pack(side=tk.RIGHT, padx=3)
        btn_add = ttk.Button(btns, text="넣기", command=lambda: on_ok())
        btn_add.pack(side=tk.RIGHT, padx=3)

        def set_buttons_state(st):
            for b in (btn_refresh, btn_refresh_reboot, btn_add, btn_cancel):
                try:
                    b.config(state=st)
                except Exception:
                    pass

        def safe_after(func, *args):
            try:
                if dlg.winfo_exists():
                    dlg.after(0, lambda: func(*args))
            except Exception:
                pass

        def do_refresh(with_reboot):
            set_buttons_state(tk.DISABLED)
            status_var.set("다시 켜는 중..." if with_reboot
                           else "다시 연결하는 중...")

            def worker():
                try:
                    ok = self._reboot_device() if with_reboot \
                        else self._reconnect_device()
                    if not ok:
                        raise RuntimeError("다시 연결하지 못했습니다")
                    data = safe_command(rm.FetchFile, "MeasDataV05.dat")
                    new_records = parse_measdata(data)
                    new_sorted = sorted(
                        new_records,
                        key=lambda r: (r['datetime'], r['counter']),
                        reverse=True)
                    safe_after(on_refresh_done, new_sorted, None)
                except Exception as e:
                    safe_after(on_refresh_done, None, e)

            threading.Thread(target=worker, daemon=True).start()

        def on_refresh_done(new_records, error):
            set_buttons_state(tk.NORMAL)
            if error:
                status_var.set(f"오류: {error}")
                return
            state['records'] = new_records
            update_header()
            rebuild_list()
            status_var.set(f"새로 고쳤습니다. 측정값 {len(new_records)}개.")
            try:
                self._update_status_bar()
            except Exception:
                pass

        def on_ok():
            sel = listbox.curselection()
            if sel:
                result['rec'] = state['records'][sel[0]]
            dlg.destroy()

        def on_cancel():
            dlg.destroy()

        listbox.bind("<Double-Button-1>", lambda ev: on_ok())
        dlg.protocol("WM_DELETE_WINDOW", on_cancel)

        self.wait_window(dlg)
        return result['rec']

    def _on_import_latest(self, side):
        if not self.connected:
            messagebox.showerror("오류", "RM200 과 연결되어 있지 않습니다")
            return
        if self.busy:
            return

        self._set_busy(True, "측정 기록 읽는 중...")

        def worker():
            try:
                data = safe_command(rm.FetchFile, "MeasDataV05.dat")
                records = parse_measdata(data)
                if not records:
                    raise RuntimeError("기록 파일에 쓸 수 있는 측정값이 없습니다")
                self.after(0, lambda: self._on_pick_records(side, records, None))
            except Exception as e:
                self.after(0, lambda e=e: self._on_pick_records(side, None, e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_import_both(self):
        if not self.connected:
            messagebox.showerror("오류", "RM200 과 연결되어 있지 않습니다")
            return
        if self.busy:
            return

        self._set_busy(True, "측정 기록 읽는 중...")

        def worker():
            try:
                data = safe_command(rm.FetchFile, "MeasDataV05.dat")
                records = parse_measdata(data)
                records.sort(key=lambda r: (r['datetime'], r['counter']))
                if len(records) < 2:
                    raise RuntimeError("기록 파일에 측정값이 2개 이상 있어야 합니다")
                ref = records[-2]
                smp = records[-1]
                self.after(0, lambda: self._on_import_both_done(ref, smp, None))
            except Exception as e:
                self.after(0, lambda e=e: self._on_import_both_done(None, None, e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_import_both_done(self, ref, smp, error):
        self._set_busy(False)
        if error:
            self._set_status(f"가져오기 오류: {error}")
            messagebox.showerror("오류", str(error))
            return

        age_ref = record_age_seconds(ref)
        age_smp = record_age_seconds(smp)

        msg = (f"마지막 측정값 2개를 가져올까요?\n\n"
               f"기준색 (마지막에서 두 번째):\n"
               f"  {ref['datetime']}  ({format_age(age_ref)})\n"
               f"  L*={ref['sample_lab'][0]:.2f} "
               f"a*={ref['sample_lab'][1]:.2f} "
               f"b*={ref['sample_lab'][2]:.2f}\n\n"
               f"비교색 (마지막):\n"
               f"  {smp['datetime']}  ({format_age(age_smp)})\n"
               f"  L*={smp['sample_lab'][0]:.2f} "
               f"a*={smp['sample_lab'][1]:.2f} "
               f"b*={smp['sample_lab'][2]:.2f}")

        if messagebox.askyesno("측정값 2개 가져오기", msg):
            self.state_data['ref']['measurements'].append(ref['sample_lab'])
            self.state_data['smp']['measurements'].append(smp['sample_lab'])
            self._update_panel('ref')
            self._update_panel('smp')
            self._set_status("마지막 측정값 2개를 가져왔습니다")
        else:
            self._set_status("가져오기를 취소했습니다")

    def _on_clear(self, side):
        if not self.state_data[side]['measurements']:
            return
        side_ru = "기준색" if side == 'ref' else "비교색"
        if messagebox.askyesno("지우기", f"{side_ru} 측정을 모두 지울까요?"):
            self.state_data[side]['measurements'].clear()
            self._update_panel(side)
            self._set_status(f"{side_ru} 측정값을 지웠습니다")

    def _update_panel(self, side):
        w = self.widgets[side]
        measurements = self.state_data[side]['measurements']

        w['swatch'].delete("all")
        SW = max(300, w['swatch'].winfo_width())
        SH = max(120, w['swatch'].winfo_height())
        if not measurements:
            w['swatch'].create_text(SW / 2, SH / 2, text="자료 없음", fill="#888",
                                    font=('맑은 고딕', 12))
            w['lab_var'].set("—")
        else:
            L = sum(m[0] for m in measurements) / len(measurements)
            a = sum(m[1] for m in measurements) / len(measurements)
            b = sum(m[2] for m in measurements) / len(measurements)
            r, g, b_ = lab_to_rgb(L, a, b)
            color = f"#{r:02x}{g:02x}{b_:02x}"
            w['swatch'].create_rectangle(0, 0, SW, SH,
                                         fill=color, outline=color)
            brightness = (r * 299 + g * 587 + b_ * 114) / 1000
            txt_color = 'black' if brightness > 128 else 'white'
            w['swatch'].create_text(SW / 2, SH / 2 - 14, text=color.upper(),
                                    fill=txt_color,
                                    font=("Consolas", 16, "bold"))
            w['swatch'].create_text(SW / 2, SH / 2 + 18,
                                    text=f"{len(measurements)}회 평균",
                                    fill=txt_color, font=("맑은 고딕", 11))
            w['lab_var'].set(f"L*={L:7.3f}  a*={a:7.3f}  b*={b:7.3f}")
        self._show_nearest_pantone(side)

        w['listbox'].config(state=tk.NORMAL)
        w['listbox'].delete('1.0', tk.END)
        for i, (L, a, b) in enumerate(measurements, 1):
            w['listbox'].insert(tk.END,
                                f"#{i:>2}:  L={L:7.3f}  a={a:7.3f}  b={b:7.3f}\n")
        w['listbox'].config(state=tk.DISABLED)

    # ---- Ver 0.13: 잰 색을 팬톤에서 찾기 ----
    # ---- Ver 0.42: 출장에서 잰 색 한꺼번에 불러오기 ----
    # 기계에 쌓인 측정 기록 파일(MeasDataV05.dat)을 읽기만 합니다. 기계 안의 기록은 지우지 않습니다.
    def _bulk_path(self):
        return os.path.join(os.path.dirname(os.path.abspath(PALETTES_FILE)), ".sync", "imported_records.json")

    @staticmethod
    def _bulk_key(r):
        return f"{r.get('datetime')}|{r.get('counter')}|{r.get('id')}"

    def _bulk_done_keys(self):
        try:
            with open(self._bulk_path(), 'r', encoding='utf-8') as f:
                return set(json.load(f))
        except Exception:
            return set()

    def _bulk_mark(self, keys):
        done = self._bulk_done_keys() | set(keys)
        p = self._bulk_path()
        try:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p + ".tmp", 'w', encoding='utf-8') as f:
                json.dump(sorted(done), f, ensure_ascii=False)
            os.replace(p + ".tmp", p)
        except Exception:
            pass

    def _bulk_import(self):
        if not self.connected:
            messagebox.showerror("출장에서 잰 색", "먼저 RM200을 USB로 연결하십시오.")
            return
        if self.busy:
            messagebox.showinfo("출장에서 잰 색", "기계가 다른 일을 하는 중입니다. 잠시 뒤에 다시 누르십시오.")
            return
        from PIL import Image, ImageDraw
        W = tk.Toplevel(self)
        W.title("출장에서 잰 색 한꺼번에 불러오기")
        W.geometry("1040x640")
        W.transient(self)
        self._bulk_win = W
        st = {'recs': [], 'on': set(), 'imgs': {}, 'busy': False}
        today = dt.datetime.now().strftime('%Y-%m-%d')
        tk.Label(W, text="기계에 쌓인 측정값을 모두 읽어 옵니다. 고른 색을 내 팔레트에 한 번에 넣습니다.\n"
                         "방금 잰 것이 목록에 없으면 [다시 켜고 다시 읽기]를 누르십시오. 기계가 다시 켜질 때 기록을 파일에 적습니다(교정은 그대로).",
                 justify=tk.LEFT, anchor='w', font=('맑은 고딕', 10), fg='#1e3a5f').pack(fill=tk.X, padx=12, pady=(10, 4))
        fr = ttk.Frame(W); fr.pack(fill=tk.BOTH, expand=True, padx=12)
        sty = ttk.Style(W); sty.configure('Bulk.Treeview', rowheight=30, font=('맑은 고딕', 10))
        cols = ('when', 'dev', 'lab', 'pt', 'state')
        tv = ttk.Treeview(fr, columns=cols, style='Bulk.Treeview', selectmode='none')
        for c, t, w in (('#0', '고르기 · 색', 90), ('when', '잰 때', 150), ('dev', '기계가 고른 색', 220),
                        ('lab', 'L  a  b', 170), ('pt', '가장 가까운 팬톤 (ΔE)', 250), ('state', '', 80)):
            tv.heading(c, text=t); tv.column(c, width=w, stretch=(c in ('dev', 'pt')))
        sb = ttk.Scrollbar(fr, orient=tk.VERTICAL, command=tv.yview); tv.configure(yscrollcommand=sb.set)
        tv.pack(side=tk.LEFT, fill=tk.BOTH, expand=True); sb.pack(side=tk.LEFT, fill=tk.Y)
        tv.tag_configure('old', foreground='#888')
        self._bulk_tv = tv

        def img(i):
            r = st['recs'][i]; on = i in st['on']
            k = (on, r['_rgb'])
            if k not in st['imgs']:
                im = Image.new('RGBA', (176, 88), (0, 0, 0, 0)); d = ImageDraw.Draw(im)
                if on:
                    d.ellipse((8, 8, 80, 80), outline=(30, 111, 217, 255), width=7, fill=(255, 255, 255, 255))
                    d.ellipse((24, 24, 64, 64), fill=(30, 111, 217, 255))
                else:
                    d.ellipse((8, 8, 80, 80), outline=(150, 150, 150, 255), width=7, fill=(255, 255, 255, 255))
                d.rounded_rectangle((100, 6, 170, 82), radius=10, fill=r['_rgb'] + (255,), outline=(180, 180, 180, 255), width=3)
                st['imgs'][k] = ImageTk.PhotoImage(im.resize((48, 24), Image.LANCZOS))
            return st['imgs'][k]

        def fill():
            tv.delete(*tv.get_children())
            for i, r in enumerate(st['recs']):
                L, a, b = r['sample_lab']
                tv.insert('', 'end', iid=str(i), image=img(i), text='',
                          values=(r['datetime'], (r.get('name') or '-') + (f"  [{r['fandeck']}]" if r.get('fandeck') else ''),
                                  f"{L:6.2f} {a:6.2f} {b:6.2f}", r['_pt'], '들여옴' if r['_old'] else '새 것'),
                          tags=('old',) if r['_old'] else ())
            n_new = sum(1 for r in st['recs'] if not r['_old'])
            status.set(f"기계 기록 {len(st['recs'])}개 (새 것 {n_new}개) · 고른 것 {len(st['on'])}개")

        def redraw(i):
            if tv.exists(str(i)):
                tv.item(str(i), image=img(i))
            status.set(f"기계 기록 {len(st['recs'])}개 · 고른 것 {len(st['on'])}개")

        def click(e):
            row = tv.identify_row(e.y)
            if not row:
                return
            i = int(row)
            st['on'].symmetric_difference_update({i})
            redraw(i)
        tv.bind('<Button-1>', click)

        def pick(kind):
            st['on'] = set(i for i, r in enumerate(st['recs']) if kind == 'all' or (kind == 'new' and not r['_old']))
            for i in range(len(st['recs'])):
                redraw(i)

        bar = ttk.Frame(W); bar.pack(fill=tk.X, padx=12, pady=(6, 0))
        ttk.Button(bar, text="새 것 모두 고르기", command=lambda: pick('new')).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text="모두 고르기", command=lambda: pick('all')).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar, text="모두 풀기", command=lambda: pick('none')).pack(side=tk.LEFT, padx=2)
        b_read = ttk.Button(bar, text="다시 읽기", command=lambda: read(False)); b_read.pack(side=tk.RIGHT, padx=2)
        b_rb = ttk.Button(bar, text="다시 켜고 다시 읽기", command=lambda: read(True)); b_rb.pack(side=tk.RIGHT, padx=2)

        bar2 = ttk.Frame(W); bar2.pack(fill=tk.X, padx=12, pady=(8, 0))
        ttk.Label(bar2, text="넣을 팔레트:").pack(side=tk.LEFT)
        pal_var = tk.StringVar(value=f"출장 측정/{today}")
        ttk.Entry(bar2, textvariable=pal_var, width=30).pack(side=tk.LEFT, padx=4)
        share_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(bar2, text="공용 기록에도 올리기 (모바일 폰 앱·다른 PC에서도 보임)", variable=share_var).pack(side=tk.LEFT, padx=10)
        self._bulk_pal_var, self._bulk_share_var, self._bulk_st = pal_var, share_var, st

        bar3 = ttk.Frame(W); bar3.pack(fill=tk.X, padx=12, pady=8)
        b_go = ttk.Button(bar3, text="고른 색 내 팔레트에 넣기", command=lambda: put()); b_go.pack(side=tk.LEFT, padx=2)
        ttk.Button(bar3, text="고른 색 엑셀(CSV)로 저장...", command=lambda: csv_save()).pack(side=tk.LEFT, padx=2)
        ttk.Button(bar3, text="닫기", command=W.destroy).pack(side=tk.RIGHT, padx=2)
        status = tk.StringVar(value="기계 기록을 읽는 중...")
        tk.Label(W, textvariable=status, anchor='w', font=('맑은 고딕', 10, 'bold'), fg='#2e7d32').pack(fill=tk.X, padx=12, pady=(0, 8))
        self._bulk_status = status

        def prep(records):
            done = self._bulk_done_keys()
            out = []
            for r in sorted(records, key=lambda r: (r['datetime'], r['counter']), reverse=True):
                L, a, b = r['sample_lab']
                r = dict(r)
                r['_rgb'] = tuple(lab_to_rgb(L, a, b))
                try:
                    h = self._nearest_pantone(L, a, b)
                    r['_pt'] = f"{h[0][1][0]} ({h[0][0]:.2f})" if h else '-'
                    r['_ptn'] = h[0][1][0] if h else ''
                except Exception:
                    r['_pt'], r['_ptn'] = '-', ''
                r['_old'] = self._bulk_key(r) in done
                out.append(r)
            return out

        def read(reboot):
            if st['busy']:
                return
            if reboot and not messagebox.askyesno("다시 켜고 다시 읽기",
                    "기계를 다시 켭니다. 방금 잰 것까지 기록 파일에 적힙니다.\n교정(0점)은 그대로 남습니다. 할까요?", parent=W):
                return
            st['busy'] = True
            status.set("기계를 다시 켜는 중..." if reboot else "기계 기록을 읽는 중...")
            for b in (b_read, b_rb, b_go):
                b.config(state=tk.DISABLED)

            def worker():
                err, recs = None, None
                try:
                    if reboot and not self._reboot_device():
                        raise RuntimeError("기계를 다시 켠 뒤 연결하지 못했습니다")
                    recs = parse_measdata(safe_command(rm.FetchFile, "MeasDataV05.dat") or b'')
                except Exception as ex:
                    err = ex
                self.after(0, lambda: done_read(recs, err))
            threading.Thread(target=worker, daemon=True).start()

        def done_read(recs, err):
            st['busy'] = False
            if not W.winfo_exists():
                return
            for b in (b_read, b_rb, b_go):
                b.config(state=tk.NORMAL)
            if err is not None:
                status.set(f"읽지 못했습니다: {err}")
                return
            st['recs'] = prep(recs or [])
            st['on'] = set(i for i, r in enumerate(st['recs']) if not r['_old'])
            fill()
            if not st['recs']:
                status.set("기계에 측정 기록이 없습니다. 방금 쟀다면 [다시 켜고 다시 읽기]를 누르십시오.")

        def chosen():
            return [st['recs'][i] for i in sorted(st['on'])]

        def put():
            rs = chosen()
            if not rs:
                messagebox.showinfo("출장에서 잰 색", "고른 색이 없습니다. 왼쪽 동그라미를 눌러 고르십시오.", parent=W)
                return
            name = pal_var.get().strip().strip('/') or f"출장 측정/{today}"
            p = self.palettes.setdefault(name, {'entries': []})
            for r in reversed(rs):   # 먼저 잰 것이 위로
                d = r['datetime'][5:16]
                label = f"{d} {r.get('name') or r.get('_ptn') or '측정'}".strip()
                p['entries'].append({'name': label, 'lab': tuple(float(x) for x in r['sample_lab'])})
            self._save_palettes()
            self._bulk_mark([self._bulk_key(r) for r in rs])
            try:
                self.palettes_tab_selector_var.set(name)
                self._refresh_palette_list()
                self._refresh_palette_entries()
            except Exception:
                pass
            msg = f"'{name}' 팔레트에 {len(rs)}색을 넣었습니다."
            if share_var.get() and getattr(self, '_cloud_on', False):
                items = []
                for r in rs:
                    t = r['datetime']
                    items.append({'name': r.get('name') or r.get('_ptn') or '측정', 'deck': r.get('fandeck') or '출장 측정',
                                  'lab': [round(float(x), 2) for x in r['sample_lab']], 'who': self._pc_name,
                                  'when': f"{int(t[5:7])}/{int(t[8:10])} {t[11:16]}", 't': int(time.time())})

                def up():
                    try:
                        ok = cloud.add_log(items, self._pc_name)
                    except Exception:
                        ok = False
                    self.after(0, lambda: status.set(status.get() + (" 공용 기록에도 올렸습니다." if ok else " 공용 기록에는 올리지 못했습니다(인터넷 확인).")))
                threading.Thread(target=up, daemon=True).start()
            for r in rs:
                r['_old'] = True
            st['on'] = set()
            fill()
            status.set(msg)
            self._set_status(msg)

        def csv_save():
            rs = chosen() or st['recs']
            if not rs:
                return
            path = filedialog.asksaveasfilename(parent=W, title="엑셀(CSV)로 저장", defaultextension=".csv",
                                                initialfile=f"출장측정_{today}.csv", filetypes=[("CSV", "*.csv")])
            if not path:
                return
            with open(path, 'w', encoding='utf-8-sig', newline='') as f:
                import csv
                w = csv.writer(f)
                w.writerow(['잰 때', '기계가 고른 색', '견본책', 'L', 'a', 'b', '가장 가까운 팬톤 (ΔE)'])
                for r in rs:
                    L, a, b = r['sample_lab']
                    w.writerow([r['datetime'], r.get('name', ''), r.get('fandeck', ''), f"{L:.2f}", f"{a:.2f}", f"{b:.2f}", r['_pt']])
            status.set(f"엑셀(CSV)로 저장했습니다: {path}")

        self._bulk_read, self._bulk_put = read, put
        read(False)

    def _deck_file(self):
        return os.path.join(os.path.dirname(PALETTES_FILE), 'pc_deck.json')

    def _deck_load(self):
        try:
            with open(self._deck_file(), encoding='utf-8') as f:
                js = json.load(f)
            self._mat_name = js.get('mat', '') if any(m['n'] == js.get('mat') for m in self._mats().get('m', [])) else ''
            v = self._deck_plain(js.get('deck', ''))
            for x in self._deck_values():
                if self._deck_plain(x) == v:
                    return x
        except Exception:
            pass
        return self.DECK_AUTO

    def _deck_changed(self):
        try:
            with open(self._deck_file(), 'w', encoding='utf-8') as f:
                json.dump({'deck': self._deck_var.get(), 'mat': getattr(self, '_mat_name', '')}, f, ensure_ascii=False)
        except Exception:
            pass
        for sd in ('ref', 'smp'):
            try:
                self._show_nearest_pantone(sd)
            except Exception:
                pass

    def _nearest_pantone(self, L, a, b, n=1, deck=None):
        allc = [(c, d) for d in pantone_decks() if not deck or d.get('ko') == deck for c in d['colors']]
        # 빠른 1차 거르기(ΔE76) 뒤 ΔE2000 으로 다시 줄 세움
        pre = sorted(allc, key=lambda x: (x[0][1] - L) ** 2 + (x[0][2] - a) ** 2 + (x[0][3] - b) ** 2)[:80]
        sc = sorted(((de2000(L, a, b, c[1], c[2], c[3]), c, d) for c, d in pre), key=lambda x: x[0])
        return sc[:n]

    def _show_nearest_pantone(self, side):
        w = self.widgets[side]
        if 'pt_var' not in w:
            return
        ms = self.state_data[side]['measurements']
        w['pt_chip'].delete('all')
        if not ms:
            w['pt_var'].set("가장 가까운 팬톤: 측정하면 여기에 나옵니다")
            return
        L, a, b = (sum(m[i] for m in ms) / len(ms) for i in range(3))
        keys = self._deck_keys()
        dk = keys[0]
        try:
            hit = [(dE, (nm, lab[0], lab[1], lab[2]), {'ko': dkn}) for dE, nm, dkn, lab in self._rank_for(L, a, b, dk, 5)]   # Ver 0.58: 1~5순위
        except Exception:
            hit = []
        if not hit:
            w['pt_var'].set("가장 가까운 팬톤: 팬톤 자료를 읽지 못했습니다")
            return
        mine = '#%02x%02x%02x' % lab_to_rgb(L, a, b)
        w['pt_chip'].create_rectangle(0, 0, 20, 52, fill=mine, outline='')
        w['pt_chip'].create_text(10, 46, text='잰', font=('맑은 고딕', 7), fill='#fff' if L < 55 else '#000')
        lines = []
        for i, (dE, c, d) in enumerate(hit):
            rgb = '#%02x%02x%02x' % lab_to_rgb(c[1], c[2], c[3])
            x0 = 22 + i * 22
            w['pt_chip'].create_rectangle(x0, 0, x0 + 20, 52, fill=rgb, outline='#1e3a5f' if i == 0 else '')
            w['pt_chip'].create_text(x0 + 10, 46, text=str(i + 1), font=('맑은 고딕', 7, 'bold'),
                                     fill='#fff' if c[1] < 55 else '#000')
            feel = ("거의 같음" if dE <= 1 else "자세히 보면 다름" if dE <= 2
                    else "차이가 보임" if dE <= 5 else "다른 색")
            name = c[0].replace('PANTONE® ', 'PANTONE ')
            lines.append(f"{i + 1}순위  {name}  ΔE {dE:.2f} ({feel})" + ('' if dk else f"  · {d['ko']}"))
        mat = self._mat_get()
        more = []
        for k in keys[1:3]:
            h2 = self._rank_for(L, a, b, k, 1)
            if h2:
                more.append(f"{k if not k.startswith('pal:') else k[4:]} 1순위 {h2[0][1]} ΔE {h2[0][0]:.2f}")
        head = (f"재질 {mat['n']} → " if mat else "") + self._deck_label(dk)
        ck = self._ckb_rank(L, a, b, 5) if ('pal:' + self.CKB) not in keys[:1] else []
        ckl = ("\n조광 CKB: " + " / ".join(f"{i + 1}위 {nm} ΔE {d:.2f}" for i, (d, nm, _k, _l) in enumerate(ck))) if ck else ''
        w['pt_var'].set(head + "\n" + "\n".join(lines) + ("\n다음 견본책: " + " / ".join(more) if more else "") + ckl + "\n누르면 가까운 순서 40색")

    # ---- Ver 0.20: 우리 물건(내 팔레트)에서 가장 비슷한 색 찾기 ----
    def _find_own(self, side):
        ms = self.state_data[side]['measurements']
        if not ms:
            messagebox.showinfo("우리 물건에서 찾기",
                                f"{'기준색' if side == 'ref' else '비교색'}을 먼저 [측정]하거나 [가져오기] 하십시오.")
            return
        if not any(p['entries'] for p in self.palettes.values()):
            messagebox.showinfo("우리 물건에서 찾기",
                                "내 팔레트에 색이 없습니다.\n[내 팔레트] 칸에서 LVT·벽지·마루 같은 팔레트를 만들고\n"
                                "견본을 [새 색 측정해 넣기]로 넣어 두십시오.")
            return
        L, a, b = (sum(m[i] for m in ms) / len(ms) for i in range(3))
        w = getattr(self, '_own_win', None)
        if w is not None:
            try:
                w.destroy()
            except Exception:
                pass
        w = tk.Toplevel(self)
        self._own_win = w
        w.title("우리 물건에서 가장 비슷한 색")
        w.configure(bg='#ffffff')
        w.transient(self)
        top = tk.Frame(w, bg='#ffffff'); top.pack(fill=tk.X, padx=12, pady=(10, 4))
        tk.Label(top, text=f"잰 색 ({len(ms)}회 평균)  L {L:.1f}  a {a:.1f}  b {b:.1f}", bg='#ffffff',
                 font=('맑은 고딕', 11, 'bold'), fg='#1e3a5f').pack(side=tk.LEFT)
        tk.Label(top, text="   찾을 곳:", bg='#ffffff', font=('맑은 고딕', 11)).pack(side=tk.LEFT)
        scopes = ['모든 팔레트'] + self._pal_folders(self.palettes.keys())
        var = tk.StringVar(value=getattr(self, '_own_scope', '모든 팔레트')
                           if getattr(self, '_own_scope', '모든 팔레트') in scopes else '모든 팔레트')
        cb = ttk.Combobox(top, textvariable=var, values=scopes, state='readonly', width=28,
                          font=('맑은 고딕', 11))
        cb.pack(side=tk.LEFT, padx=6)
        tk.Label(w, text="ΔE 1 이하면 눈으로 거의 같음, 2 이하면 자세히 보면 다름, 5 넘으면 다른 색",
                 bg='#ffffff', fg='#777', font=('맑은 고딕', 9)).pack(anchor='w', padx=12)
        cv = tk.Canvas(w, width=640, height=10 * 58 + 8, bg='#ffffff', highlightthickness=0)
        cv.pack(padx=12, pady=8)

        def fill(e=None):
            self._own_scope = scope = var.get()
            hits = []
            for name, p in self.palettes.items():
                if scope != '모든 팔레트' and not (name == scope or name.startswith(scope + '/')):
                    continue
                for en in p['entries']:
                    l2, a2, b2 = en['lab']
                    hits.append((de2000(L, a, b, l2, a2, b2), name, en))
            hits.sort(key=lambda x: x[0])
            self._own_hits = hits[:10]
            cv.delete('all')
            mine = '#%02x%02x%02x' % lab_to_rgb(L, a, b)
            if not hits:
                cv.create_text(320, 40, text="이 폴더에는 색이 없습니다", fill='#888',
                               font=('맑은 고딕', 12))
                return
            for i, (dE, name, en) in enumerate(hits[:10]):
                y = 4 + i * 58
                rgb = '#%02x%02x%02x' % lab_to_rgb(*en['lab'])
                cv.create_rectangle(0, y, 50, y + 50, fill=mine, outline='')
                cv.create_rectangle(50, y, 100, y + 50, fill=rgb, outline='')
                cv.create_rectangle(0, y, 100, y + 50, outline='#ccc')
                feel = ("거의 같음" if dE <= 1 else "자세히 보면 다름" if dE <= 2
                        else "차이가 보임" if dE <= 5 else "다른 색")
                col = '#2e7d32' if dE <= 1 else '#ef6c00' if dE <= 2 else '#c62828'
                cv.create_text(116, y + 15, anchor='w', text=f"{i + 1}.  {en['name']}",
                               font=('맑은 고딕', 12, 'bold'), fill='#222')
                cv.create_text(116, y + 37, anchor='w', text=f"{name}", font=('맑은 고딕', 10), fill='#666')
                cv.create_text(630, y + 25, anchor='e', text=f"ΔE {dE:.2f}  {feel}",
                               font=('맑은 고딕', 12, 'bold'), fill=col)
        cb.bind('<<ComboboxSelected>>', fill)
        tk.Label(w, text="색 조각 왼쪽 반은 잰 색, 오른쪽 반은 우리 물건입니다.", bg='#ffffff', fg='#777',
                 font=('맑은 고딕', 9)).pack(anchor='w', padx=12)
        tk.Button(w, text="닫기", command=w.destroy, relief=tk.FLAT, padx=16, pady=3,
                  font=('맑은 고딕', 11), cursor='hand2').pack(pady=(4, 12))
        fill()

    # ======================================================================
    #  Ver 0.58: 무엇을 재나요(재질 215가지) · 내가 가진 견본책 · 모든 견본책 1~5순위
    # ======================================================================
    DECK_AUTO, DECK_OWN, DECK_ALL = '재질에 맞춰 (재질 없으면 모든 견본책)', '내가 가진 견본책 8권', '모든 견본책'

    def _mats(self):
        if getattr(self, '_mats_cache', None) is None:
            try:
                with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'materials.json'), encoding='utf-8') as f:
                    self._mats_cache = json.load(f)
            except Exception:
                self._mats_cache = {'groups': [], 'own': [], 'm': []}
        return self._mats_cache

    def _deck_values(self):
        own = {}
        for o in self._mats().get('own', []):
            if o.get('k'):
                own.setdefault(o['k'], []).append(o['ko'])
        return [self.DECK_AUTO, self.DECK_OWN, self.DECK_ALL] + [
            d.get('ko', '') + (f"  ★ {', '.join(own[d.get('ko')])}" if d.get('ko') in own else '') for d in pantone_decks()]

    @staticmethod
    def _deck_plain(v):
        return (v or '').split('  ★ ')[0]

    def _mat_get(self):
        n = getattr(self, '_mat_name', '')
        return next((m for m in self._mats().get('m', []) if m['n'] == n), None)

    def _own_pal_books(self):
        out = []
        for o in self._mats().get('own', []):
            p = o.get('pal')
            if p and any((k == p or k.startswith(p + '/')) and self.palettes[k].get('entries') for k in self.palettes):
                out.append('pal:' + p)
        return out

    def _deck_keys(self, sel=None):
        """찾을 견본책 차례. None = 모든 견본책, 'pal:이름' = 내 팔레트에 직접 재서 넣은 견본책."""
        sel = self._deck_plain(sel if sel is not None else (self._deck_var.get() if hasattr(self, '_deck_var') else ''))
        mat = self._mat_get()
        if sel == self.DECK_ALL:
            return [None]
        if sel == self.DECK_OWN:
            ks = []
            for o in self._mats().get('own', []):
                if o.get('k') and o['k'] not in ks:
                    ks.append(o['k'])
            pref = (mat or {}).get('d', [])
            ks.sort(key=lambda k: pref.index(k) if k in pref else 9)
            return ks + self._own_pal_books()
        if sel and sel != self.DECK_AUTO:
            return [sel]
        if mat and mat.get('d'):
            return list(mat['d'])
        return [None]

    def _rank_for(self, L, a, b, key, n=5):
        """[(ΔE, 이름, 견본책 이름, lab)]"""
        if key and key.startswith('pal:'):
            p = key[4:]
            items = [(e['name'], tuple(e['lab']), k) for k in self.palettes if k == p or k.startswith(p + '/')
                     for e in self.palettes[k].get('entries', [])]
            sc = sorted(((de2000(L, a, b, *lab), nm, k, lab) for nm, lab, k in items), key=lambda x: x[0])
            return sc[:n]
        return [(dE, c[0].replace('PANTONE® ', ''), d.get('ko', ''), (c[1], c[2], c[3]))
                for dE, c, d in self._nearest_pantone(L, a, b, n, key)]

    # ---- Ver 0.93: 조광페인트 CKB Ver.2 (직접 잰 칩, 공용 내 팔레트 "조광페인트 CKB Ver.2", 이름 "CKB0162 · 6.8Y 9.4/1.2") ----
    CKB = '조광페인트 CKB Ver.2'

    def _ckb_items(self):
        return [(e['name'], tuple(e['lab'])) for k in self.palettes if k == self.CKB or k.startswith(self.CKB + '/')
                for e in self.palettes[k].get('entries', [])]

    def _ckb_rank(self, L, a, b, n=5):
        return sorted(((de2000(L, a, b, *lab), nm, self.CKB, lab) for nm, lab in self._ckb_items()), key=lambda x: x[0])[:n]

    def _ckb_rows(self, L, a, b):
        ck = self._ckb_rank(L, a, b, 5)
        if not ck:
            return []
        rows = [(f"\n조광페인트 CKB Ver.2 (직접 잰 칩 {len(self._ckb_items())}개 중)\n", 'h')]
        for i, (dE, nm, _k, _l) in enumerate(ck):
            rows.append((f"  {i + 1}위  {nm}  ΔE {dE:.2f}\n",))
        return rows

    @staticmethod
    def _ckb_norm(t):
        d = re.sub(r'\D', '', str(t or ''))
        return ('CKB' + d[-4:].zfill(4)) if d else ''

    def _ckb_add_side(self, side):
        ms = self.state_data[side]['measurements']
        if not ms:
            messagebox.showinfo("조광 CKB", f"{'기준색' if side == 'ref' else '비교색'}에서 칩을 먼저 [측정]하거나 [가져오기] 하십시오.")
            return
        lab = tuple(round(sum(m[i] for m in ms) / len(ms), 2) for i in range(3))
        self._ckb_save(lab)

    def _ckb_save(self, lab):
        nx = getattr(self, '_ckb_next', '')
        no = simpledialog.askstring("조광 CKB 칩으로 넣기", "칩 번호 (예: CKB0162 또는 162):", initialvalue=nx, parent=self)
        no = self._ckb_norm(no)
        if not no:
            return
        mun = (simpledialog.askstring("조광 CKB 칩으로 넣기", f"{no} 먼셀 (칩에 적힌 것, 없으면 비워 두고 확인) 예: 6.8Y 9.4/1.2:", parent=self) or '').strip()
        p = self.palettes.setdefault(self.CKB, {'entries': []})
        old = [e for e in p['entries'] if e['name'].split(' · ')[0] == no]
        if old and not messagebox.askyesno("조광 CKB", f"{no} 은(는) 이미 쌓여 있습니다 (예전 색과 차이 ΔE {de2000(*old[0]['lab'], *lab):.2f}).\n새로 잰 색으로 바꿀까요?"):
            return
        p['entries'] = [e for e in p['entries'] if e['name'].split(' · ')[0] != no]
        p['entries'].append({'name': f"{no} · {' '.join(mun.split())}" if mun else no, 'lab': tuple(lab)})
        p['entries'].sort(key=lambda e: e['name'])
        self._save_palettes()
        try:
            self._refresh_palette_list()
        except Exception:
            pass
        self._ckb_next = 'CKB' + str(int(no[3:]) + 1).zfill(4)
        self._set_status(f"조광 {no} 넣음 (L {lab[0]:.1f} a {lab[1]:.1f} b {lab[2]:.1f}) · 쌓인 칩 {len(self._ckb_items())}개 · 다음 {self._ckb_next}. 모바일 폰에도 곧 보입니다")

    def _deck_label(self, k):
        if not k:
            return '모든 견본책'
        if k.startswith('pal:'):
            return k[4:] + ' (직접 잰 칩)'
        own = [o['ko'] for o in self._mats().get('own', []) if o.get('k') == k]
        return k + (f" — 가진 책: {', '.join(own)}" if own else '')

    def _mat_window(self, after=None):
        """재질 고르기 창: 글로 찾기 + 종류별 목록."""
        mats = self._mats()
        w = tk.Toplevel(self); w.title("무엇을 재나요? (재질 고르기)"); w.transient(self); w.geometry('560x620')
        tk.Label(w, text="재는 물건의 재질을 고르면 맞는 팬톤 견본책부터 찾습니다. 글로 써서 찾아도 됩니다.",
                 font=('맑은 고딕', 10), fg='#444').pack(anchor='w', padx=10, pady=(10, 4))
        q = tk.StringVar()
        e = ttk.Entry(w, textvariable=q, font=('맑은 고딕', 12)); e.pack(fill=tk.X, padx=10)
        e.focus_set()
        tree = ttk.Treeview(w, show='tree', height=22)
        tree.pack(fill=tk.BOTH, expand=True, padx=10, pady=6)
        info = tk.StringVar(value="")
        tk.Label(w, textvariable=info, justify=tk.LEFT, wraplength=530, fg='#1e3a5f',
                 font=('맑은 고딕', 10)).pack(anchor='w', padx=10)

        def norm(t):
            return ''.join(ch for ch in str(t).lower() if ch not in ' ()·,.-_/~!?')

        def score(m, Q):
            n = norm(m['n']); core = norm(m['n'].split('(')[0])
            sc = 0
            if Q in (n, core):
                sc = 100
            elif len(core) >= 2 and core in Q:
                sc = 70 + len(core)
            elif len(core) == 1 and Q.startswith(core):
                sc = 55
            elif Q in n:
                sc = 60 + len(Q)
            for al in m['a'].split():
                A = norm(al)
                if len(A) < 2:
                    continue
                if A == Q:
                    sc = max(sc, 90)
                elif A in Q:
                    sc = max(sc, 50 + len(A))
                elif Q in A and len(Q) >= 2:
                    sc = max(sc, 40 + len(Q))
            return sc

        def fill(*_):
            tree.delete(*tree.get_children())
            Q = norm(q.get())
            if Q:
                hits = sorted(((score(m, Q), i) for i, m in enumerate(mats['m'])), reverse=True)
                for sc, i in hits[:30]:
                    if sc:
                        tree.insert('', 'end', iid=f"m{i}", text=f"{mats['m'][i]['n']}   ({mats['m'][i]['g']})")
            else:
                for g in mats['groups']:
                    gid = tree.insert('', 'end', text=g, open=False)
                    for i, m in enumerate(mats['m']):
                        if m['g'] == g:
                            tree.insert(gid, 'end', iid=f"m{i}", text=m['n'])
        q.trace_add('write', fill)
        fill()

        def show(_=None):
            s = tree.selection()
            if s and s[0].startswith('m'):
                m = mats['m'][int(s[0][1:])]
                info.set(f"찾는 순서: " + ' → '.join(f"{i + 1} {d}" for i, d in enumerate(m['d'] or ['모든 견본책']))
                         + (f"\n{m['t']}" if m['t'] else ''))
        tree.bind('<<TreeviewSelect>>', show)

        def pick(_=None):
            s = tree.selection()
            if not (s and s[0].startswith('m')):
                if not q.get().strip():
                    return
                ch = tree.get_children()
                if not ch:
                    messagebox.showinfo("재질", "목록에 없습니다. 종류별 목록에서 골라 주십시오.", parent=w)
                    return
                s = [ch[0]]
            self._mat_set(mats['m'][int(s[0][1:])]['n'])
            w.destroy()
            if after:
                after()
        tree.bind('<Double-1>', pick)
        e.bind('<Return>', pick)
        bb = tk.Frame(w); bb.pack(fill=tk.X, padx=10, pady=8)
        ttk.Button(bb, text="이 재질로", command=pick).pack(side=tk.LEFT)
        ttk.Button(bb, text="재질 지우기 (모든 견본책)", command=lambda: (self._mat_set(''), w.destroy(), after and after())).pack(side=tk.LEFT, padx=6)
        ttk.Button(bb, text="닫기", command=w.destroy).pack(side=tk.RIGHT)

    def _mat_set(self, name):
        self._mat_name = name or ''
        try:
            for v in getattr(self, '_mat_vars', []):
                v.set(f"재질: {self._mat_name or '고르지 않음'}")
        except Exception:
            pass
        self._deck_changed()
        try:
            self._ph_redo()
        except Exception:
            pass

    # ======================================================================
    #  Ver 0.58: 사진으로 찾기 (흰 A4 종이로 카메라·불빛 색 바로잡기)
    # ======================================================================
    GUIDE_AUTO = ("[색 확인용 사진 찍는 법 - 자동 모드]\n"
                  "1. 플래시는 끕니다. 해가 직접 들지 않는 창가 낮 빛이나 밝은 흰 형광등 아래에서 찍습니다.\n"
                  "2. 흰 A4 복사지 한 장을 바닥에 놓고, 모바일 폰을 종이와 나란하게(위에서 똑바로) 30cm 높이에서 찍습니다. 종이가 화면을 가득 채우게 합니다.\n"
                  "3. 같은 자리, 같은 높이, 같은 불빛에서 본품(시료)을 놓고 찍습니다. 본품이 여러 장이면 한 장씩 같은 방법으로 찍습니다.\n"
                  "4. 그림자와 반짝이는 반사가 사진에 들어가지 않게 합니다.\n"
                  "5. 더 정확하게 하려면 흰 종이 위에 본품을 반쯤 걸쳐 올려 한 장에 같이 찍어 주십시오.\n"
                  "6. 사진은 줄이지 말고 원본 그대로 보내 주십시오(카카오톡은 \"원본\" 으로 보내기).")
    GUIDE_PRO = ("[색 확인용 사진 찍는 법 - 프로 모드]\n"
                 "삼성 모바일 폰: 카메라 → 더보기 → 프로 / 아이폰은 자동 모드 안내대로 찍어 주십시오.\n"
                 "1. 플래시 끔. 해가 직접 들지 않는 창가 낮 빛이나 밝은 흰 형광등 아래.\n"
                 "2. 화이트밸런스(WB): 5000K~5500K 로 고정 (자동 WB 쓰지 않기)\n"
                 "3. ISO: 100 (어두우면 200까지)\n"
                 "4. 셔터 속도: 흰 A4 종이를 찍었을 때 종이가 하얗게 날아가지 않는 값 (보통 실내 1/30~1/60초, 창가 1/125초). 화면의 노출 막대가 0 근처면 됩니다.\n"
                 "5. 조리개: 모바일 폰이 정한 값 그대로 (바꿀 수 있는 기종이면 F2.4 정도)\n"
                 "6. 초점: 자동. 모바일 폰은 종이와 나란하게, 30cm 높이.\n"
                 "7. 위 설정 그대로 흰 A4 종이 한 장 → 같은 자리에서 본품을 한 장씩 찍습니다. 중간에 설정을 바꾸지 않습니다.\n"
                 "8. 사진은 원본 그대로 보내 주십시오(카카오톡은 \"원본\" 으로 보내기).")
    PAPER = (95.0, 0.0, -3.0)

    @staticmethod
    def _s2l(v):
        v /= 255.0
        return ((v + 0.055) / 1.055) ** 2.4 if v > 0.04045 else v / 12.92

    @staticmethod
    def _lin2lab(R, G, B):
        x = (R * 0.4124 + G * 0.3576 + B * 0.1805) / 0.95047
        y = R * 0.2126 + G * 0.7152 + B * 0.0722
        z = (R * 0.0193 + G * 0.1192 + B * 0.9505) / 1.08883
        h = lambda t: t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116
        x, y, z = h(x), h(y), h(z)
        return (116 * y - 16, 500 * (x - y), 200 * (y - z))

    @staticmethod
    def _lab2lin(L, a, b):
        fy = (L + 16) / 116; fx = fy + a / 500; fz = fy - b / 200
        iv = lambda t: t ** 3 if t ** 3 > 0.008856 else (t - 16 / 116) / 7.787
        X, Y, Z = 0.95047 * iv(fx), iv(fy), 1.08883 * iv(fz)
        return (3.2406 * X - 1.5372 * Y - 0.4986 * Z, -0.9689 * X + 1.8758 * Y + 0.0415 * Z,
                0.0557 * X - 0.2040 * Y + 1.0570 * Z)

    def _area_lin(self, im, x, y, s):
        """PIL 그림(RGB)에서 (x,y) 둘레 평균 색(선형) + 하얗게 날아간 비율."""
        W, H = im.size
        box = (max(0, int(x - s)), max(0, int(y - s)), min(W, int(x + s + 1)), min(H, int(y + s + 1)))
        px = list(im.crop(box).getdata())
        if not px:
            return (0, 0, 0), 0
        lut = [self._s2l(i) for i in range(256)]
        n = len(px)
        R = sum(lut[p[0]] for p in px) / n; G = sum(lut[p[1]] for p in px) / n; B = sum(lut[p[2]] for p in px) / n
        clip = sum(1 for p in px if max(p[:3]) >= 250) / n
        return (R, G, B), clip

    def _ph_correct(self, lin, white):
        if not white:
            return self._lin2lab(*lin)
        t = self._lab2lin(*self.PAPER)
        return self._lin2lab(*[min(1.0, v * t[i] / max(white[i], 1e-4)) for i, v in enumerate(lin)])

    def _tab_photo(self, nb):
        frame = ttk.Frame(nb, padding=8)
        nb.add(frame, text="사진으로 찾기")
        self._ph_frame = frame
        self._ph = {'white': None, 'white1': None, 'im': None, 'mode': tk.StringVar(value='A'), 'tap': 's',
                    'last': None, 'files': [], 'A': [], 'Ai': 0, 'Apos': None}
        left = ttk.Frame(frame); left.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        right = ttk.Frame(frame, width=420); right.pack(side=tk.RIGHT, fill=tk.Y, padx=(8, 0))
        row = ttk.Frame(left); row.pack(fill=tk.X)
        # Ver 0.90: 같은 견본을 원하는 만큼(5장·10장…) 찍어 흰 종이로 장마다 바로잡은 뒤 평균
        ttk.Radiobutton(row, text="여러 장 평균 (권장)", value='A', variable=self._ph['mode'],
                        command=self._ph_redo).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Radiobutton(row, text="사진 두 장 (A4 먼저)", value='2', variable=self._ph['mode'],
                        command=self._ph_redo).pack(side=tk.LEFT)
        ttk.Radiobutton(row, text="한 장에 같이 (흰 종이 → 잴 곳 차례로 누르기)", value='1', variable=self._ph['mode'],
                        command=self._ph_redo).pack(side=tk.LEFT, padx=8)
        row2 = ttk.Frame(left); row2.pack(fill=tk.X, pady=4)
        tk.Button(row2, text="① A4 흰 종이 사진 열기", command=self._ph_open_white, relief=tk.FLAT, padx=10,
                  font=('맑은 고딕', 10, 'bold'), bg='#455a64', fg='white', cursor='hand2').pack(side=tk.LEFT)
        tk.Button(row2, text="② 본판 사진 열기 (여러 장 가능)", command=self._ph_open, relief=tk.FLAT, padx=10,
                  font=('맑은 고딕', 10, 'bold'), bg='#1e6fd9', fg='white', cursor='hand2').pack(side=tk.LEFT, padx=6)
        ttk.Button(row2, text="흰 종이 누르기", command=lambda: self._ph.update(tap='w') or self._set_status("사진 속 흰 종이를 누르십시오")).pack(side=tk.LEFT)
        rowA = ttk.Frame(left); rowA.pack(fill=tk.X, pady=(0, 4))
        tk.Button(rowA, text="여러 장 평균: 견본 사진 더하기 (5장·10장… 원하는 만큼)", command=self._pha_open, relief=tk.FLAT, padx=10,
                  font=('맑은 고딕', 10, 'bold'), bg='#2e7d32', fg='white', cursor='hand2').pack(side=tk.LEFT)
        ttk.Button(rowA, text="잴 곳 고치기", command=lambda: self._ph.update(tap='s') or self._set_status("사진 속 잴 곳(견본)을 누르십시오. 고친 자리는 다음에 더하는 사진에도 씁니다")).pack(side=tk.LEFT, padx=4)
        ttk.Button(rowA, text="평균에 넣기/빼기", command=self._pha_toggle).pack(side=tk.LEFT)
        ttk.Button(rowA, text="고른 사진 빼기", command=self._pha_del).pack(side=tk.LEFT, padx=4)
        ttk.Button(rowA, text="모두 빼기", command=self._pha_clear).pack(side=tk.LEFT)
        ttk.Label(left, foreground='#2e7d32', text="여러 장 평균: 같은 견본을 흰 A4 종이 위에 반쯤 걸쳐 올리고 불빛·자리를 바꿔 가며 여러 장 찍으십시오. 장마다 흰 종이로 바로잡아 평균을 내고, 혼자 튀는 사진은 저절로 뺍니다. ▢ 흰 종이 · ○ 잴 곳").pack(anchor='w')
        self._ph_wst = tk.StringVar(value="아직 흰 종이 사진이 없습니다.")
        ttk.Label(left, textvariable=self._ph_wst, foreground='#555').pack(anchor='w')
        self._ph_cv = tk.Canvas(left, bg='#f4f6fa', highlightthickness=1, highlightbackground='#d5dbe5', cursor='crosshair')
        self._ph_cv.pack(fill=tk.BOTH, expand=True, pady=4)
        self._ph_cv.bind('<Button-1>', self._ph_click)
        self._ph_cv.bind('<Configure>', lambda e: self._ph_draw())
        # 오른쪽: 재질·견본책, 결과, 여러 장 목록, 촬영 안내
        r1 = ttk.Frame(right); r1.pack(fill=tk.X)
        mv = tk.StringVar(value=f"재질: {getattr(self, '_mat_name', '') or '고르지 않음'}")
        self._mat_vars = getattr(self, '_mat_vars', []) + [mv]
        ttk.Button(r1, textvariable=mv, command=lambda: self._mat_window()).pack(side=tk.LEFT)
        self._ph_deck = tk.StringVar(value=self.DECK_AUTO)
        cb = ttk.Combobox(r1, textvariable=self._ph_deck, values=self._deck_values(), state='readonly', width=30)
        cb.pack(side=tk.LEFT, padx=4)
        cb.bind('<<ComboboxSelected>>', lambda e: self._ph_redo())
        self._ph_res = tk.Text(right, height=16, width=52, font=('맑은 고딕', 10), relief=tk.FLAT, bg='#fbfcfe')
        self._ph_res.pack(fill=tk.X, pady=4)
        self._ph_res.tag_configure('h', font=('맑은 고딕', 10, 'bold'), foreground='#1e3a5f')
        bb = ttk.Frame(right); bb.pack(fill=tk.X)
        ttk.Button(bb, text="이 색을 이색 묶음에 넣기 (사진)", command=self._ph_add).pack(side=tk.LEFT)
        ttk.Button(bb, text="여러 장 모두 넣기", command=self._ph_add_all).pack(side=tk.LEFT, padx=4)
        self._ph_list = ttk.Treeview(right, columns=('f', 'lab', 'pt'), show='headings', height=5)
        for c, t, w in (('f', '사진', 120), ('lab', 'L a b (바로잡음)', 140), ('pt', '1순위', 140)):
            self._ph_list.heading(c, text=t); self._ph_list.column(c, width=w)
        self._ph_list.pack(fill=tk.X, pady=4)
        self._ph_list.bind('<<TreeviewSelect>>', lambda e: self._ph_list_pick())
        g = ttk.LabelFrame(right, text="사진 보내 주실 분께 드릴 촬영 안내", padding=4); g.pack(fill=tk.BOTH, expand=True)
        gm = tk.StringVar(value='auto')
        gt = tk.Text(g, height=9, width=52, font=('맑은 고딕', 9), wrap='word')

        def gshow():
            gt.delete('1.0', tk.END); gt.insert('1.0', self.GUIDE_AUTO if gm.get() == 'auto' else self.GUIDE_PRO)
        gr = ttk.Frame(g); gr.pack(fill=tk.X)
        ttk.Radiobutton(gr, text="자동 모드", value='auto', variable=gm, command=gshow).pack(side=tk.LEFT)
        ttk.Radiobutton(gr, text="프로 모드", value='pro', variable=gm, command=gshow).pack(side=tk.LEFT, padx=6)

        def gcopy():
            self.clipboard_clear(); self.clipboard_append(gt.get('1.0', tk.END).strip())
            self._set_status("촬영 안내를 복사했습니다. 카카오톡·문자에 붙여 넣으십시오")
        ttk.Button(gr, text="안내 복사", command=gcopy).pack(side=tk.RIGHT)
        gt.pack(fill=tk.BOTH, expand=True)
        gshow()
        self._ph_text("[여러 장 평균 (권장)] 같은 견본 사진을 원하는 만큼(5장 이상 권장) 더하십시오.\n두 장 방식은 ① A4 흰 종이 사진 → ② 본판 사진을 여십시오.\n사진은 기계보다 오차가 큽니다(보통 ΔE 3~6).")

    def _ph_text(self, t, rows=None):
        w = self._ph_res
        w.config(state=tk.NORMAL); w.delete('1.0', tk.END); w.insert('1.0', t)
        for h in rows or []:
            w.insert(tk.END, h[0], h[1] if len(h) > 1 else ())
        w.config(state=tk.DISABLED)

    def _ph_load(self, path, maxs=1400):
        from PIL import Image, ImageOps
        im = Image.open(path)
        try:
            im = ImageOps.exif_transpose(im)
        except Exception:
            pass
        im = im.convert('RGB')
        k = min(1.0, maxs / max(im.size))
        if k < 1:
            im = im.resize((max(1, int(im.size[0] * k)), max(1, int(im.size[1] * k))))
        return im

    def _ph_open_white(self):
        p = filedialog.askopenfilename(title="A4 흰 종이 사진", filetypes=[("사진", "*.jpg *.jpeg *.png *.heic *.webp *.bmp"), ("모든 파일", "*.*")])
        if not p:
            return
        try:
            im = self._ph_load(p, 900)
        except Exception as e:
            messagebox.showerror("사진", f"열지 못했습니다: {e}")
            return
        W, H = im.size
        lin, clip = self._area_lin(im, W / 2, H / 2, min(W, H) / 4)
        self._ph['white'] = lin
        self._ph_wst.set(self._ph_white_say(lin, clip))
        self._ph_redo()

    def _ph_white_say(self, lin, clip):
        L, a, b = self._lin2lab(*lin)
        Y = lin[0] * 0.2126 + lin[1] * 0.7152 + lin[2] * 0.0722
        if clip > 0.25:
            return "흰 종이가 하얗게 날아갔습니다(너무 밝음). 다시 찍는 것이 좋습니다. 지금 사진으로도 찾지만 오차가 큽니다."
        if Y < 0.12:
            return "흰 종이가 너무 어둡게 찍혔습니다. 더 밝은 곳에서 찍으십시오."
        cast = (" 노란빛(따뜻한 불빛)이 돌아 바로잡습니다." if b > 6 else " 푸른빛이 돌아 바로잡습니다." if b < -6
                else " 붉은빛이 돌아 바로잡습니다." if a > 5 else " 초록빛이 돌아 바로잡습니다." if a < -5 else "")
        return f"흰 종이 읽음 ✔ 밝기 {L:.0f}%.{cast}"

    def _ph_open(self):
        if self._ph['mode'].get() == 'A':
            self._ph['mode'].set('2')
        ps = filedialog.askopenfilenames(title="본판 사진 여러 장 고르기 — Ctrl을 누른 채 하나씩 누르거나, Shift로 처음~끝, Ctrl+A로 모두", filetypes=[("사진", "*.jpg *.jpeg *.png *.webp *.bmp"), ("모든 파일", "*.*")])
        if not ps:
            return
        self._ph['files'] = list(ps)
        self._ph_show(ps[0])
        self._ph_multi()

    def _ph_show(self, path):
        try:
            self._ph['im'] = self._ph_load(path)
        except Exception as e:
            messagebox.showerror("사진", f"열지 못했습니다: {e}")
            return
        self._ph['name'] = os.path.basename(path)
        self._ph['white1'] = None
        im = self._ph['im']
        if self._ph['mode'].get() == '1':
            self._ph['tap'] = 'w'; self._ph['last'] = None
            self._ph_draw()
            self._ph_text("먼저 사진 속 흰 종이를 누르십시오. 그다음 잴 곳을 누르십시오.")
            return
        self._ph['last'] = (im.size[0] / 2, im.size[1] / 2, max(4, min(im.size) / 12))
        self._ph_draw()
        self._ph_redo()

    def _ph_draw(self):
        c = self._ph_cv
        c.delete('all')
        im = self._ph.get('im')
        if im is None:
            return
        from PIL import ImageTk
        W, H = max(50, c.winfo_width()), max(50, c.winfo_height())
        k = min(W / im.size[0], H / im.size[1])
        self._ph['k'] = k
        self._ph['tk'] = ImageTk.PhotoImage(im.resize((max(1, int(im.size[0] * k)), max(1, int(im.size[1] * k)))))
        c.create_image(0, 0, anchor='nw', image=self._ph['tk'])
        if self._ph['mode'].get() == 'A':
            p = self._pha_cur()
            if p and p['im'] is im:
                W0, H0 = im.size
                wx, wy = p['w'][0] * W0 * k, p['w'][1] * H0 * k
                c.create_rectangle(wx - 14, wy - 14, wx + 14, wy + 14, outline='white', width=3, dash=(4, 2))
                c.create_rectangle(wx - 16, wy - 16, wx + 16, wy + 16, outline='#1e6fd9', width=1)
                sx, sy = p['s'][0] * W0 * k, p['s'][1] * H0 * k
                c.create_oval(sx - 12, sy - 12, sx + 12, sy + 12, outline='white', width=3)
                c.create_oval(sx - 14, sy - 14, sx + 14, sy + 14, outline='black', width=1)
            return
        if self._ph.get('last'):
            x, y, s = self._ph['last']
            c.create_oval(x * k - 12, y * k - 12, x * k + 12, y * k + 12, outline='white', width=3)
            c.create_oval(x * k - 14, y * k - 14, x * k + 14, y * k + 14, outline='black', width=1)

    def _ph_click(self, e):
        im = self._ph.get('im')
        if im is None:
            return
        k = self._ph.get('k', 1)
        x, y = e.x / k, e.y / k
        if self._ph['mode'].get() == 'A':
            p = self._pha_cur()
            if not p or p['im'] is not im:
                return
            t = self._ph.get('tap') or 's'
            p[t] = [min(1, max(0, x / im.size[0])), min(1, max(0, y / im.size[1]))]
            self._ph['Apos'] = {'w': list(p['w']), 's': list(p['s'])}
            self._pha_calc(p); self._ph['tap'] = 's'
            self._set_status(("흰 종이 자리를 고쳤습니다. " + p['wsay']) if t == 'w' else f"{self._ph['Ai'] + 1}번째 사진의 잴 곳을 고쳤습니다. 평균을 다시 냈습니다")
            self._ph_draw(); self._ph_redo()
            return
        if self._ph['mode'].get() == '1' and self._ph['tap'] == 'w':
            lin, clip = self._area_lin(im, x, y, max(4, im.size[0] / 40))
            self._ph['white1'] = lin; self._ph['tap'] = 's'
            self._ph_wst.set(self._ph_white_say(lin, clip) + " 이제 잴 곳을 누르십시오.")
            self._ph_redo()
            return
        self._ph['last'] = (x, y, max(3, im.size[0] / 60))
        self._ph_draw()
        self._ph_redo()

    def _ph_lab(self):
        im, last = self._ph.get('im'), self._ph.get('last')
        if im is None or not last:
            return None, None
        lin, _ = self._area_lin(im, *last)
        white = self._ph['white'] if self._ph['mode'].get() == '2' else self._ph['white1']
        return self._ph_correct(lin, white), self._lin2lab(*lin) if white else None

    # ---- Ver 0.90: 여러 장 평균 ----
    def _pha_cur(self):
        A = self._ph.get('A') or []
        i = self._ph.get('Ai', 0)
        return A[i] if 0 <= i < len(A) else None

    def _pha_auto_white(self, im):
        sm = im.resize((96, max(1, int(96 * im.size[1] / im.size[0])))) if im.size[0] > 96 else im
        W, H = sm.size; n = 12; best = None
        px = sm.load()
        for gy in range(n):
            for gx in range(n):
                x0, x1 = int(gx * W / n + W / n * .2), int((gx + 1) * W / n - W / n * .2)
                y0, y1 = int(gy * H / n + H / n * .2), int((gy + 1) * H / n - H / n * .2)
                vals = [px[x, y] for y in range(y0, max(y0 + 1, y1)) for x in range(x0, max(x0 + 1, x1)) if x < W and y < H]
                if not vals:
                    continue
                k = len(vals)
                R = sum(v[0] for v in vals) / k; G = sum(v[1] for v in vals) / k; B = sum(v[2] for v in vals) / k
                m = (R + G + B) / 3
                sd = (sum(((v[0] + v[1] + v[2]) / 3 - m) ** 2 for v in vals) / k) ** .5
                clip = sum(1 for v in vals if max(v) >= 250) / k
                score = m - (max(R, G, B) - min(R, G, B)) * 1.5 - sd * 2 - (60 if clip > .5 else 0)
                if best is None or score > best[0]:
                    best = (score, (gx + .5) / n, (gy + .5) / n)
        return [best[1], best[2]] if best else [.15, .15]

    def _pha_calc(self, p):
        im = p['im']; W, H = im.size
        wl, wc = self._area_lin(im, p['w'][0] * W, p['w'][1] * H, max(4, min(W, H) / 30))
        sl, _ = self._area_lin(im, p['s'][0] * W, p['s'][1] * H, max(3, min(W, H) / 40))
        p['wsay'] = self._ph_white_say(wl, wc)
        p['bad'] = wc > 0.25 or (wl[0] * 0.2126 + wl[1] * 0.7152 + wl[2] * 0.0722) < 0.12
        p['lab'] = tuple(round(v, 2) for v in self._ph_correct(sl, wl))

    def _pha_open(self):
        ps = filedialog.askopenfilenames(title="같은 견본 사진 여러 장 고르기 — Ctrl을 누른 채 하나씩 누르거나, Shift로 처음~끝, Ctrl+A로 모두 (5장 이상 권장)", filetypes=[("사진", "*.jpg *.jpeg *.png *.webp *.bmp"), ("모든 파일", "*.*")])
        if not ps:
            return
        self._ph['mode'].set('A')
        self._pha_add(ps)

    def _pha_add(self, ps):
        A = self._ph['A']
        for i, path in enumerate(ps):
            self._set_status(f"지금 하는 일: 견본 사진 {len(ps)}장 읽기 · {i + 1}번째 ({round((i + 1) / len(ps) * 100)}%)")
            try:
                self.update_idletasks()
            except Exception:
                pass
            try:
                im = self._ph_load(path, 800)
            except Exception:
                continue
            pos = self._ph.get('Apos')
            p = {'im': im, 'name': os.path.basename(path), 'use': True, 'out': False, 'keep': False,
                 'w': list(pos['w']) if pos else self._pha_auto_white(im), 's': list(pos['s']) if pos else [.5, .5]}
            self._pha_calc(p); A.append(p)
        self._ph['Ai'] = len(A) - 1
        cur = self._pha_cur()
        if cur:
            self._ph['im'] = cur['im']; self._ph['name'] = cur['name']
        self._set_status(f"견본 사진 {len(A)}장으로 평균을 냅니다 (100%). ▢ 흰 종이·○ 잴 곳 자리가 맞는지 보십시오")
        self._ph_draw(); self._ph_redo()

    def _pha_toggle(self):
        p = self._pha_cur()
        if p:
            p['use'] = not p['use']; p['out'] = False; p['keep'] = True
            self._ph_redo()

    def _pha_del(self):
        A = self._ph['A']; i = self._ph.get('Ai', 0)
        if 0 <= i < len(A):
            A.pop(i); self._ph['Ai'] = max(0, min(i, len(A) - 1))
            cur = self._pha_cur(); self._ph['im'] = cur['im'] if cur else None
            self._ph_draw(); self._ph_redo()

    def _pha_clear(self):
        if self._ph['A'] and messagebox.askyesno("사진", f"넣은 견본 사진 {len(self._ph['A'])}장을 모두 뺄까요? (사진 파일은 그대로 남습니다)"):
            self._ph['A'] = []; self._ph['Ai'] = 0; self._ph['Apos'] = None; self._ph['im'] = None
            self._ph_draw(); self._ph_redo()

    @staticmethod
    def _pha_mean(L):
        return tuple(round(sum(p['lab'][i] for p in L) / len(L), 2) for i in range(3))

    def _pha_result(self):
        A = self._ph['A']
        t = self._ph_list
        t.delete(*t.get_children())
        if not A:
            self._ph['lab'] = None
            self._ph_text("[여러 장 평균] 아직 견본 사진이 없습니다. [여러 장 평균: 견본 사진 더하기]로 같은 견본 사진을 5장 이상 넣으십시오.")
            return
        cand = [p for p in A if p['use'] or p['out']]
        if len(cand) >= 3:
            m0 = self._pha_mean(cand)
            ds = [de2000(*m0, *p['lab']) for p in cand]
            med = sorted(ds)[len(ds) // 2]
            for p, d in zip(cand, ds):
                if not p['keep']:
                    p['out'] = d > max(3, med * 2.5); p['use'] = not p['out']
        else:
            for p in cand:
                if not p['keep']:
                    p['out'] = False; p['use'] = True
        U = [p for p in A if p['use']]
        avg = self._pha_mean(U) if U else None
        for i, p in enumerate(A):
            d = de2000(*avg, *p['lab']) if avg else None
            mark = '✔' if p['use'] else ('튀어서 뺌' if p['out'] else '뺌')
            t.insert('', 'end', iid=str(i), values=(f"{i + 1}. {p['name']} [{mark}]", f"{p['lab'][0]:.1f} {p['lab'][1]:.1f} {p['lab'][2]:.1f}",
                                                    f"평균에서 ΔE {d:.2f}" if d is not None else ''))
        try:
            t.selection_set(str(self._ph.get('Ai', 0)))
        except Exception:
            pass
        if not U:
            self._ph['lab'] = None
            self._ph_text("평균에 쓸 사진이 없습니다. 목록에서 사진을 고르고 [평균에 넣기/빼기]를 누르십시오.")
            return
        self._ph['lab'] = avg; self._ph['name'] = f"{len(U)}장 평균"
        ds = [de2000(*avg, *p['lab']) for p in U]
        sp = sum(ds) / len(ds)
        trust = ("사진이 적습니다. 5장 이상 찍으면 더 정확합니다" if len(U) < 3 else "사진끼리 거의 같습니다 — 믿을 만합니다" if sp <= 1
                 else "사진끼리 조금 다릅니다 — 보통" if sp <= 2.5 else "사진끼리 차이가 큽니다 — 불빛을 고르게 해서 더 찍어 보십시오")
        L, a, b = avg
        rows = [(f"견본 사진 {len(U)}장 평균" + (f" ({len(A)}장 중 {len(A) - len(U)}장 뺌)" if len(A) > len(U) else '')
                 + f"\nL {L:.1f}  a {a:.1f}  b {b:.1f}\n", 'h'),
                (f"흰 종이로 장마다 바로잡은 뒤 평균 · 평균에서 떨어진 정도 평균 ΔE {sp:.2f} (가장 먼 사진 {max(ds):.2f})\n{trust}\n",)]
        bad = [str(i + 1) for i, p in enumerate(A) if p.get('bad')]
        if bad:
            rows.append((f"⚠ {', '.join(bad)}번째 사진은 흰 종이가 너무 밝거나 어둡습니다.\n",))
        mat = self._mat_get()
        if mat:
            rows.append((f"재질: {mat['n']}\n",))
        for j, key in enumerate(self._deck_keys(self._ph_deck.get())[:3]):
            hit = self._rank_for(L, a, b, key, 5)
            if not hit:
                continue
            rows.append((f"\n{j + 1}번째 견본책: {self._deck_label(key)}\n", 'h'))
            for i, (dE, nm, dk, _) in enumerate(hit):
                rows.append((f"  {i + 1}순위  {nm}  ΔE {dE:.2f}" + ('' if key else f"  · {dk}") + "\n",))
        it = self._cm_item() if hasattr(self, 'cm_tree') else None
        if it and it.get('master'):
            dE = de2000(*it['master'], L, a, b)
            rows.append((f"\n이색 묶음 '{it['name']}' 원본과 ΔE {dE:.2f} → {self._cm_verdict(dE, it)}\n", 'h'))
        if ('pal:' + self.CKB) not in self._deck_keys(self._ph_deck.get())[:3]:
            rows += self._ckb_rows(L, a, b)
        rows.append(("\n목록에서 사진을 고르면 왼쪽에 크게 보입니다. 자리가 틀렸으면 [잴 곳 고치기]·[흰 종이 누르기] 뒤 사진을 누르십시오. [이 색을 이색 묶음에 넣기]는 평균 색을 넣습니다.",))
        self._ph_text('', rows)

    def _ph_redo(self):
        if not hasattr(self, '_ph_res'):
            return
        if self._ph['mode'].get() == 'A':
            cur = self._pha_cur()
            self._ph['im'] = cur['im'] if cur else None
            self._ph_draw()
            return self._pha_result()
        lab, raw = self._ph_lab()
        if lab is None:
            return
        L, a, b = lab
        self._ph['lab'] = lab
        rows = [(f"{'흰 종이로 바로잡은 색' if raw else '바로잡지 않은 색 (흰 종이 없음)'}\nL {L:.1f}  a {a:.1f}  b {b:.1f}"
                 + (f"   (바로잡기 전 L {raw[0]:.0f} a {raw[1]:.0f} b {raw[2]:.0f})" if raw else '') + "\n", 'h')]
        mat = self._mat_get()
        if mat:
            rows.append((f"재질: {mat['n']}\n",))
        for j, key in enumerate(self._deck_keys(self._ph_deck.get())[:3]):
            hit = self._rank_for(L, a, b, key, 5)
            if not hit:
                continue
            rows.append((f"\n{j + 1}번째 견본책: {self._deck_label(key)}\n", 'h'))
            for i, (dE, nm, dk, _) in enumerate(hit):
                rows.append((f"  {i + 1}순위  {nm}  ΔE {dE:.2f}" + ('' if key else f"  · {dk}") + "\n",))
        it = self._cm_item() if hasattr(self, 'cm_tree') else None
        if it and it.get('master'):
            dE = de2000(*it['master'], L, a, b)
            rows.append((f"\n이색 묶음 '{it['name']}' 원본과 ΔE {dE:.2f} → {self._cm_verdict(dE, it)}\n", 'h'))
        if ('pal:' + self.CKB) not in self._deck_keys(self._ph_deck.get())[:3]:
            rows += self._ckb_rows(L, a, b)
        rows.append(("\n사진은 기계보다 오차가 큽니다(보통 ΔE 3~6). 고른 칩을 실제 견본책에서 꺼내 대 보십시오.",))
        self._ph_text('', rows)

    def _ph_multi(self):
        t = self._ph_list
        t.delete(*t.get_children())
        self._ph['multi'] = []
        fs = self._ph['files']
        if len(fs) < 2 or self._ph['mode'].get() != '2':
            return
        for i, p in enumerate(fs):
            self._set_status(f"지금 하는 일: 사진 {len(fs)}장 읽기 · {i + 1}번째 ({round((i + 1) / len(fs) * 100)}%)")
            self.update_idletasks()
            try:
                im = self._ph_load(p, 700)
            except Exception:
                continue
            lin, _ = self._area_lin(im, im.size[0] / 2, im.size[1] / 2, max(4, min(im.size) / 12))
            lab = self._ph_correct(lin, self._ph['white'])
            hit = self._rank_for(*lab, self._deck_keys(self._ph_deck.get())[0], 1)
            self._ph['multi'].append((os.path.basename(p), lab))
            t.insert('', 'end', iid=str(i), values=(os.path.basename(p), f"{lab[0]:.1f} {lab[1]:.1f} {lab[2]:.1f}",
                                                    hit[0][1] if hit else ''))
        self._set_status(f"사진 {len(fs)}장을 읽었습니다 (100%)")

    def _ph_list_pick(self):
        s = self._ph_list.selection()
        if s and self._ph['mode'].get() == 'A':
            i = int(s[0])
            if i != self._ph.get('Ai'):
                self._ph['Ai'] = i; cur = self._pha_cur()
                self._ph['im'] = cur['im'] if cur else None; self._ph_draw()
            return
        if s:
            self._ph_show(self._ph['files'][int(s[0])])

    def _ph_add(self):
        lab = self._ph.get('lab')
        if not lab:
            messagebox.showinfo("사진", "먼저 본판 사진을 여십시오.")
            return
        self.cm_add_sample(lab, f"사진 {self._ph.get('name', '')}", '사진')

    def _ph_add_all(self):
        ms = self._ph.get('multi') or []
        if not ms:
            messagebox.showinfo("사진", "② 본판 사진을 여러 장 열면 모두 넣을 수 있습니다.")
            return
        for nm, lab in ms:
            self.cm_add_sample(lab, f"사진 {nm}", '사진')

    def _tab_go(self, text):
        for tid in self._notebook.tabs():
            if self._notebook.tab(tid, 'text').startswith(text):
                self._notebook.select(tid)
                try:
                    self._paint_tabs()
                except Exception:
                    pass
                return

    def _goto_pantone(self, side):
        if not self.state_data[side]['measurements']:
            messagebox.showinfo("팬톤에서 찾기",
                                f"{'기준색' if side == 'ref' else '비교색'}을 먼저 [측정]하거나 [가져오기] 하십시오.")
            return
        try:
            self.pt_deck_var.set('모든 팬덱')
        except Exception:
            pass
        self._tab_go('팬톤 색 보기')
        self._pt_nearest(side)

    def _on_calculate(self):
        # --- Источник эталона ---
        src = self.ref_source_var.get()
        ref_lab = None
        src_label = ""

        if src == 'measure':
            ref_list = self.state_data['ref']['measurements']
            if not ref_list:
                messagebox.showwarning(
                    "자료가 모자랍니다",
                    "기준색을 직접 넣거나 측정하십시오.")
                return
            ref_lab = tuple(sum(m[i] for m in ref_list) / len(ref_list)
                            for i in range(3))
            src_label = "기준색(측정값)"
        elif src == 'cmyk':
            try:
                c = float(self.man_c_var.get())
                m = float(self.man_m_var.get())
                y = float(self.man_y_var.get())
                k = float(self.man_k_var.get())
            except Exception as e:
                messagebox.showerror("입력 오류", f"CMYK 값이 잘못됐습니다: {e}")
                return
            ref_lab = cmyk_to_lab(c, m, y, k)
            src_label = f"기준색 (CMYK {c:.0f},{m:.0f},{y:.0f},{k:.0f})"
        elif src == 'rgb':
            try:
                r = int(self.man_r_var.get())
                g = int(self.man_g_var.get())
                b = int(self.man_b_var.get())
            except Exception as e:
                messagebox.showerror("입력 오류", f"RGB 값이 잘못됐습니다: {e}")
                return
            ref_lab = srgb_to_lab(r, g, b)
            src_label = f"기준색 (RGB {r},{g},{b})"
        else:
            return

        # --- Образец ---
        smp_list = self.state_data['smp']['measurements']
        if not smp_list:
            messagebox.showwarning(
                "자료가 모자랍니다",
                "비교색을 한 번 이상 측정하십시오.")
            return
        smp_lab = tuple(sum(m[i] for m in smp_list) / len(smp_list)
                        for i in range(3))

        # --- 비교 방식 ---
        palette_name = self.compare_palette_var.get()

        if palette_name == PSEUDO_CMYK:
            text = format_result_cmyk(ref_lab, smp_lab,
                                      icc_path=self.icc,
                                      threshold=self.threshold)
            header = f"=== 방식: CMYK ===\n{src_label}\n" \
                     f"비교색 ({len(smp_list)}회 평균)\n\n"
            text = header + text
        else:
            pal = self._palette_by_name(palette_name)
            if not pal or not pal['entries']:
                messagebox.showwarning(
                    "팔레트",
                    f"팔레트 '{palette_name}' 이(가) 비어 있습니다.")
                return
            try:
                n_max = int(self.n_mix_var.get())
                if n_max < 1:
                    n_max = 1
            except Exception:
                n_max = 3

            mix = propose_palette_mix(ref_lab, pal['entries'], n_max)
            text = format_result_palette(ref_lab, smp_lab,
                                         palette_name, mix)
            header = f"=== 방식: 팔레트 '{palette_name}' ===\n" \
                     f"{src_label}\n" \
                     f"비교색 ({len(smp_list)}회 평균)\n\n"
            text = header + text

        self.result_text.delete('1.0', tk.END)
        self.result_text.insert(tk.END, text)
        self._set_status("계산했습니다")

    def _on_close(self):
        self._stop_live_preview()
        self._save_palettes()
        if getattr(self, '_cloud_on', False):
            try:
                cloud.leave(self._pc_id)
            except Exception:
                pass

        if self.connected:
            try:
                rm.Disconnect()
            except Exception:
                pass
        self.destroy()


# ==========================================================================
#  MAIN
# ==========================================================================

# 0.86 (2026-12-11) 모든 칸 넓은 글자(전각, 한글 입력기 Shift+Space) → 보통 글자. ２０２６ 처럼 띄엄띄엄 들어가던 것.
# 윈도우 한글 입력기는 글자를 다 만든 뒤에 칸에 넣으므로, 키를 뗄 때·칸을 떠날 때 바꿔도 글자가 두 번 들어가지 않음
def _wide_half(s):
    return ''.join(' ' if c == '\u3000' else (chr(ord(c) - 0xFEE0) if 0xFF01 <= ord(c) <= 0xFF5E else c) for c in s)


def _wide_has(s):
    return any(c == '\u3000' or 0xFF01 <= ord(c) <= 0xFF5E for c in s)


def install_wide(root):
    def fix_entry(ev):
        w = ev.widget
        try:
            if str(w.cget('state')) in ('disabled', 'readonly'):
                return
            v = w.get()
            if not _wide_has(v):
                return
            pos = w.index('insert')
            w.delete(0, 'end')
            w.insert(0, _wide_half(v))
            w.icursor(pos)
        except Exception:
            pass

    def fix_text(ev):
        w = ev.widget
        try:
            if str(w.cget('state')) == 'disabled':
                return
            v = w.get('1.0', 'end-1c')
            if not _wide_has(v):
                return
            for i, c in enumerate(v):
                if c == '\u3000' or 0xFF01 <= ord(c) <= 0xFF5E:
                    idx = '1.0+%dc' % i
                    w.delete(idx)
                    w.insert(idx, _wide_half(c))
        except Exception:
            pass
    for cls in ('Entry', 'TEntry', 'TCombobox', 'Spinbox', 'TSpinbox'):
        root.bind_class(cls, '<KeyRelease>', fix_entry, add='+')
        root.bind_class(cls, '<FocusOut>', fix_entry, add='+')
    root.bind_class('Text', '<FocusOut>', fix_text, add='+')


def main():
    ap = argparse.ArgumentParser(description="RM200 측색계")
    ap.add_argument("--icc", default=None)
    ap.add_argument("--aperture", type=int, default=1, choices=[0, 1, 2])
    ap.add_argument("--timeout", type=float, default=25.0)
    ap.add_argument("--threshold", type=float, default=1.0)

    g = ap.add_mutually_exclusive_group()
    g.add_argument("--reconnect-after-measure", action="store_true",
                   help="측정할 때마다 RM200 다시 연결")
    g.add_argument("--reboot-after-measure", action="store_true",
                   help="측정할 때마다 RM200 다시 켜기")

    args = ap.parse_args()

    for _nm, _w in (('_on_palette_delete', '팔레트 지우기'), ('_on_palette_entry_delete', '팔레트 색 지우기'), ('_on_files_delete', '기계 파일 지우기'),
                    ('_on_fd_delete', '견본책 지우기'), ('_cm_del_item', '묶음 지우기'), ('_cm_del_rec', '시료 지우기')):
        _f = getattr(AdvisorApp, _nm, None)
        if _f:
            setattr(AdvisorApp, _nm, (lambda f, w: lambda self, *a, **k: f(self, *a, **k) if self._adm.need(self, w) else None)(_f, _w))
    app = AdvisorApp(aperture=args.aperture, icc=args.icc,
                     timeout=args.timeout, threshold=args.threshold,
                     reboot_after=args.reboot_after_measure,
                     reconnect_after=args.reconnect_after_measure)
    ico = os.path.join(os.path.dirname(os.path.abspath(__file__)), "rm200color.ico")
    if os.path.exists(ico):
        try:
            app.iconbitmap(default=ico)
        except Exception:
            pass
    try:
        install_wide(app)
    except Exception:
        pass
    app.after(300, lambda: None if app._adm.gate(app) else app.destroy())
    app.mainloop()


if __name__ == "__main__":
    main()
