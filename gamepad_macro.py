"""
ゲームパッド マクロ記録・再生ツール (Gamepad Macro Recorder & Player)

特徴:
- XInput (Xbox互換コントローラー) のボタン操作と待機時間を記録
- メモ帳などで開いて編集しやすいシンプルなテキスト形式 (.txt) で保存・読込
- ViGEmBus (vgamepad) を用いた仮想Xbox 360コントローラーでの高精度な再現
"""

import atexit
import ctypes
from ctypes import wintypes
import json
import math
import os
import queue
import random
import re
import subprocess
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
import tkinter.font as tkfont
import winreg

from i18n import LANG_CODE_TO_LABEL, LANG_LABEL_TO_CODE, LANGUAGES, tr

try:
    import vgamepad as vg
    try:
        from vgamepad.win import vigem_client as _vcli
    except Exception:
        _vcli = None
    HAS_VGAMEPAD = True
except ImportError:
    vg = None
    _vcli = None
    HAS_VGAMEPAD = False


# ==========================================
# XInput 定義 (Windows標準DLLから入力を読み取る)
# ==========================================
class XINPUT_GAMEPAD(ctypes.Structure):
    _fields_ = [
        ("wButtons", wintypes.WORD),
        ("bLeftTrigger", ctypes.c_ubyte),
        ("bRightTrigger", ctypes.c_ubyte),
        ("sThumbLX", ctypes.c_short),
        ("sThumbLY", ctypes.c_short),
        ("sThumbRX", ctypes.c_short),
        ("sThumbRY", ctypes.c_short),
    ]


class XINPUT_STATE(ctypes.Structure):
    _fields_ = [
        ("dwPacketNumber", wintypes.DWORD),
        ("Gamepad", XINPUT_GAMEPAD),
    ]


class XINPUT_VIBRATION(ctypes.Structure):
    _fields_ = [
        ("wLeftMotorSpeed", wintypes.WORD),
        ("wRightMotorSpeed", wintypes.WORD),
    ]


def load_xinput():
    for dll_name in ("xinput1_4.dll", "xinput1_3.dll", "xinput9_1_0.dll"):
        try:
            dll = ctypes.windll.LoadLibrary(dll_name)
            dll.XInputGetState.argtypes = [wintypes.DWORD, ctypes.POINTER(XINPUT_STATE)]
            dll.XInputGetState.restype = wintypes.DWORD
            dll.XInputSetState.argtypes = [wintypes.DWORD, ctypes.POINTER(XINPUT_VIBRATION)]
            dll.XInputSetState.restype = wintypes.DWORD
            return dll
        except OSError:
            continue
    return None


XINPUT_DLL = load_xinput()
_INPUT_API_LOCK = threading.Lock()

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

try:
    _SET_THREAD_EXEC_STATE = ctypes.windll.kernel32.SetThreadExecutionState
    _SET_THREAD_EXEC_STATE.argtypes = [wintypes.DWORD]
    _SET_THREAD_EXEC_STATE.restype = wintypes.DWORD
except Exception:
    _SET_THREAD_EXEC_STATE = None


def set_system_keep_awake(enable):
    """Windows のシステムスリープを抑止/解除する。"""
    if _SET_THREAD_EXEC_STATE is None:
        return
    try:
        flags = ES_CONTINUOUS | ES_SYSTEM_REQUIRED if enable else ES_CONTINUOUS
        _SET_THREAD_EXEC_STATE(flags)
    except Exception:
        pass


def set_xinput_vibration(controller_index, left_speed=0, right_speed=0):
    """指定スロットの XInput コントローラーに振動値を送信する。"""
    if XINPUT_DLL is None:
        return False
    vib = XINPUT_VIBRATION(int(left_speed), int(right_speed))
    try:
        with _INPUT_API_LOCK:
            return XINPUT_DLL.XInputSetState(controller_index, ctypes.byref(vib)) == 0
    except Exception:
        return False


def send_xinput_keepalive(stop_event=None):
    """
    接続中の XInput コントローラーへごく微小な振動パルスを送り、
    無線パッドの自動電源オフ（アイドルスリープ）タイマーをリセットする。
    """
    if XINPUT_DLL is None:
        return
    active_slots = [idx for idx in range(4) if get_xinput_state(idx) is not None]
    if not active_slots:
        return
    try:
        # 8bit変換後にも確実に非ゼロとして届く最小レベルの振動 (約1%) を一瞬だけ送信
        for idx in active_slots:
            set_xinput_vibration(idx, 660, 660)
        if stop_event is not None:
            stop_event.wait(0.06)
        else:
            time.sleep(0.06)
    finally:
        for idx in active_slots:
            set_xinput_vibration(idx, 0, 0)


# ==========================================
# DirectInput / Windows Joystick (winmm.dll) 定義
# HORI製、Switch/PS系など汎用ゲームパッド向け
# ==========================================
class JOYINFOEX(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("dwXpos", wintypes.DWORD),
        ("dwYpos", wintypes.DWORD),
        ("dwZpos", wintypes.DWORD),
        ("dwRpos", wintypes.DWORD),
        ("dwUpos", wintypes.DWORD),
        ("dwVpos", wintypes.DWORD),
        ("dwButtons", wintypes.DWORD),
        ("dwButtonNumber", wintypes.DWORD),
        ("dwPOV", wintypes.DWORD),
        ("dwReserved1", wintypes.DWORD),
        ("dwReserved2", wintypes.DWORD),
    ]


try:
    WINMM_DLL = ctypes.windll.winmm
    WINMM_DLL.joyGetPosEx.argtypes = [wintypes.UINT, ctypes.POINTER(JOYINFOEX)]
    WINMM_DLL.joyGetPosEx.restype = wintypes.UINT
except OSError:
    WINMM_DLL = None

# ボタン名とXInputビットマスクの対応
BUTTON_MASKS = {
    "UP": 0x0001,
    "DOWN": 0x0002,
    "LEFT": 0x0004,
    "RIGHT": 0x0008,
    "START": 0x0010,
    "BACK": 0x0020,
    "LS": 0x0040,
    "RS": 0x0080,
    "LB": 0x0100,
    "RB": 0x0200,
    "A": 0x1000,
    "B": 0x2000,
    "X": 0x4000,
    "Y": 0x8000,
}

# vgamepad 定数マッピング
VG_BUTTON_MAP = {}
if HAS_VGAMEPAD:
    VG_BUTTON_MAP = {
        "UP": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_UP,
        "DOWN": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_DOWN,
        "LEFT": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_LEFT,
        "RIGHT": vg.XUSB_BUTTON.XUSB_GAMEPAD_DPAD_RIGHT,
        "START": vg.XUSB_BUTTON.XUSB_GAMEPAD_START,
        "BACK": vg.XUSB_BUTTON.XUSB_GAMEPAD_BACK,
        "LS": vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_THUMB,
        "RS": vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_THUMB,
        "LB": vg.XUSB_BUTTON.XUSB_GAMEPAD_LEFT_SHOULDER,
        "RB": vg.XUSB_BUTTON.XUSB_GAMEPAD_RIGHT_SHOULDER,
        "A": vg.XUSB_BUTTON.XUSB_GAMEPAD_A,
        "B": vg.XUSB_BUTTON.XUSB_GAMEPAD_B,
        "X": vg.XUSB_BUTTON.XUSB_GAMEPAD_X,
        "Y": vg.XUSB_BUTTON.XUSB_GAMEPAD_Y,
    }

# DirectInput (BTN1〜BTN12) -> 仮想Xbox360ボタンへの標準マッピング
DINPUT_TO_XBOX = {
    "BTN1": "Y",
    "BTN2": "B",
    "BTN3": "A",
    "BTN4": "X",
    "BTN5": "LB",
    "BTN6": "RB",
    "BTN7": "LT",
    "BTN8": "RT",
    "BTN9": "BACK",
    "BTN10": "START",
    "BTN11": "LS",
    "BTN12": "RS",
}

TRIGGER_THRESHOLD = 128  # 0〜255 のうち半分以上でONとみなす
STICK_DEADZONE = 0.15
STICK_CHANGE_THRESHOLD = 0.08

HOTKEY_VKS = {
    "NONE": 0,
    "F1": 0x70,
    "F2": 0x71,
    "F3": 0x72,
    "F4": 0x73,
    "F5": 0x74,
    "F6": 0x75,
    "F7": 0x76,
    "F8": 0x77,
    "F9": 0x78,
    "F10": 0x79,
    "F11": 0x7A,
    "F12": 0x7B,
    "Pause": 0x13,
    "ScrollLock": 0x91,
}
HOTKEY_NAMES = list(HOTKEY_VKS.keys())

try:
    _GET_ASYNC_KEY_STATE = ctypes.windll.user32.GetAsyncKeyState
    _GET_ASYNC_KEY_STATE.argtypes = [ctypes.c_int]
    _GET_ASYNC_KEY_STATE.restype = ctypes.c_short
except Exception:
    _GET_ASYNC_KEY_STATE = None


def is_vk_pressed(vk_code):
    if not vk_code or _GET_ASYNC_KEY_STATE is None:
        return False
    try:
        return bool(_GET_ASYNC_KEY_STATE(vk_code) & 0x8000)
    except Exception:
        return False


def set_dark_titlebar(window, dark):
    """Windows 10/11 のウィンドウタイトルバーをダーク/ライトに切り替える（非対応環境では無視）。"""
    try:
        window.update_idletasks()
        get_parent = ctypes.windll.user32.GetParent
        get_parent.argtypes = [wintypes.HWND]
        get_parent.restype = wintypes.HWND
        dwm_set_attr = ctypes.windll.dwmapi.DwmSetWindowAttribute
        dwm_set_attr.argtypes = [wintypes.HWND, wintypes.DWORD, wintypes.LPCVOID, wintypes.DWORD]
        dwm_set_attr.restype = ctypes.c_long

        hwnd = get_parent(window.winfo_id())
        if not hwnd:
            hwnd = window.winfo_id()
        val = ctypes.c_int(1 if dark else 0)
        for attr in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE (Win11 / Win10 1903+)
            res = dwm_set_attr(hwnd, attr, ctypes.byref(val), ctypes.sizeof(val))
            if res == 0:
                break
    except Exception:
        pass


def get_virtual_screen_bounds(fallback_widget=None):
    """マルチモニター環境を含む仮想スクリーン全体の領域 (x, y, width, height) を返す。"""
    try:
        u32 = ctypes.windll.user32
        vx = int(u32.GetSystemMetrics(76))  # SM_XVIRTUALSCREEN
        vy = int(u32.GetSystemMetrics(77))  # SM_YVIRTUALSCREEN
        vw = int(u32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
        vh = int(u32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
        if vw > 0 and vh > 0:
            return vx, vy, vw, vh
    except Exception:
        pass
    if fallback_widget is not None:
        try:
            return 0, 0, int(fallback_widget.winfo_screenwidth()), int(fallback_widget.winfo_screenheight())
        except Exception:
            pass
    return 0, 0, 1920, 1080


def format_duration(seconds):
    """秒数を読みやすい形式 (例: 28.50s / 4m 45s / 1h 02m 10s) に整形する。"""
    seconds = max(0.0, float(seconds))
    if seconds < 60.0:
        return f"{seconds:.2f}s"
    total_sec = int(round(seconds))
    mins, secs = divmod(total_sec, 60)
    if mins < 60:
        return f"{mins}m {secs:02d}s"
    hours, mins = divmod(mins, 60)
    return f"{hours}h {mins:02d}m {secs:02d}s"


def _norm_xinput_axis(raw_val):
    val = max(-1.0, min(1.0, raw_val / 32767.0))
    return 0.0 if abs(val) < STICK_DEADZONE else round(val, 2)


def _norm_dinput_axis(raw_val, invert=False):
    val = (raw_val - 32767.5) / 32767.5
    if invert:
        val = -val
    val = max(-1.0, min(1.0, val))
    return 0.0 if abs(val) < STICK_DEADZONE else round(val, 2)


MACRO_HEADER = """# ==========================================
# ゲームパッド マクロ記録ファイル
# ==========================================
# 書式 (メモ帳などで自由に編集・調整できます):
#   WAIT <秒数>            ... 指定した秒数だけ待機 (例: WAIT 0.500)
#   PRESS <ボタン名>       ... ボタンを押す (例: PRESS A)
#   RELEASE <ボタン名>     ... ボタンを離す (例: RELEASE A)
#   LSTICK <x> <y>         ... 左スティック (-1.00〜1.00, 例: LSTICK 0.00 1.00)
#   RSTICK <x> <y>         ... 右スティック (-1.00〜1.00, 例: RSTICK 0.50 0.00)
#
# 使用可能なボタン名:
#   A, B, X, Y, UP, DOWN, LEFT, RIGHT,
#   LB, RB, LT, RT, LS, RS, START, BACK
# ==========================================
"""


def get_xinput_raw_gamepad(controller_index=0):
    """XInputコントローラーの生の7要素タプルを取得する。未接続または範囲外はNone。"""
    if XINPUT_DLL is None or not (0 <= controller_index <= 3):
        return None
    state = XINPUT_STATE()
    with _INPUT_API_LOCK:
        res = XINPUT_DLL.XInputGetState(controller_index, ctypes.byref(state))
    if res != 0:
        return None
    gp = state.Gamepad
    return (
        int(gp.wButtons),
        int(gp.bLeftTrigger),
        int(gp.bRightTrigger),
        int(gp.sThumbLX),
        int(gp.sThumbLY),
        int(gp.sThumbRX),
        int(gp.sThumbRY),
    )


def get_xinput_state_full(controller_index=0, exclude_slot=None):
    """XInputコントローラーのボタンと左右スティック(-1.0〜1.0)を取得する。未接続時はNone。"""
    target_slot = controller_index
    if exclude_slot is not None and controller_index == exclude_slot:
        # 指定ポートを自身の仮想パッドが占有している場合、他の物理XInputスロットを探す
        target_slot = None
        for s in range(4):
            if s != exclude_slot and get_xinput_raw_gamepad(s) is not None:
                target_slot = s
                break
        if target_slot is None:
            return None

    raw = get_xinput_raw_gamepad(target_slot)
    if raw is None:
        return None
    w_buttons, b_lt, b_rt, s_lx, s_ly, s_rx, s_ry = raw
    pressed = set()
    for name, mask in BUTTON_MASKS.items():
        if w_buttons & mask:
            pressed.add(name)
    if b_lt >= TRIGGER_THRESHOLD:
        pressed.add("LT")
    if b_rt >= TRIGGER_THRESHOLD:
        pressed.add("RT")
    ls = (_norm_xinput_axis(s_lx), _norm_xinput_axis(s_ly))
    rs = (_norm_xinput_axis(s_rx), _norm_xinput_axis(s_ry))
    return pressed, ls, rs


def get_xinput_state(controller_index=0):
    """指定インデックスのXInputコントローラー状態を取得する。未接続時はNone。"""
    full = get_xinput_state_full(controller_index)
    return full[0] if full is not None else None


def get_directinput_state_full(joy_index=0):
    """winmm.dll (DirectInput/HID互換) でボタンと左右スティックを取得する。未接続時はNone。"""
    if WINMM_DLL is None:
        return None
    info = JOYINFOEX()
    info.dwSize = ctypes.sizeof(JOYINFOEX)
    info.dwFlags = 0xFF  # JOY_RETURNALL
    with _INPUT_API_LOCK:
        res = WINMM_DLL.joyGetPosEx(joy_index, ctypes.byref(info))
    if res != 0:
        return None

    pressed = set()
    # ボタン1〜16 (最大32)
    for bit in range(32):
        if info.dwButtons & (1 << bit):
            pressed.add(f"BTN{bit + 1}")

    # 十字キー (POV: 0=上, 9000=右, 18000=下, 27000=左, 65535=未入力)
    pov = info.dwPOV
    if pov != 0xFFFF and pov < 36000:
        if pov in (31500, 0, 4500):
            pressed.add("UP")
        if pov in (4500, 9000, 13500):
            pressed.add("RIGHT")
        if pov in (13500, 18000, 22500):
            pressed.add("DOWN")
        if pov in (22500, 27000, 31500):
            pressed.add("LEFT")

    ls = (_norm_dinput_axis(info.dwXpos, False), _norm_dinput_axis(info.dwYpos, True))
    rs = (_norm_dinput_axis(info.dwZpos, False), _norm_dinput_axis(info.dwRpos, True))
    return pressed, ls, rs


def get_directinput_state(joy_index=0):
    """winmm.dll (DirectInput/HID互換) でコントローラー状態を取得する。未接続時はNone。"""
    full = get_directinput_state_full(joy_index)
    return full[0] if full is not None else None


def get_controller_state_full(controller_index=0, mode="AUTO", exclude_xinput_slot=None):
    """
    指定モードでコントローラー状態（ボタン + 左右スティック）を取得する。
    戻り値: (pressed_set, ls, rs, detected_type) または (None, None, None, None)
    """
    if mode == "XInput":
        f = get_xinput_state_full(controller_index, exclude_slot=exclude_xinput_slot)
        return (f[0], f[1], f[2], "XInput") if f is not None else (None, None, None, None)
    if mode == "DirectInput":
        f = get_directinput_state_full(controller_index)
        return (f[0], f[1], f[2], "DirectInput") if f is not None else (None, None, None, None)

    f = get_xinput_state_full(controller_index, exclude_slot=exclude_xinput_slot)
    if f is not None:
        return f[0], f[1], f[2], "XInput"
    # 自身の仮想パッドが controller_index にある場合、winmm (joyGetPosEx) でも同じ仮想パッドを拾うのを防ぐ
    if exclude_xinput_slot is not None and controller_index == exclude_xinput_slot:
        return None, None, None, None
    f = get_directinput_state_full(controller_index)
    if f is not None:
        return f[0], f[1], f[2], "DirectInput"
    return None, None, None, None


def get_controller_state(controller_index=0, mode="AUTO", exclude_xinput_slot=None):
    """
    指定モードでコントローラー状態を取得する。
    戻り値: (pressed_set, detected_type) または (None, None)
    """
    pressed, _, _, detected = get_controller_state_full(
        controller_index, mode, exclude_xinput_slot=exclude_xinput_slot
    )
    return (pressed, detected) if pressed is not None else (None, None)


def parse_macro_text(text):
    """
    テキスト形式のマクロをパースして命令リスト [(line_num, cmd, arg), ...] を返す。
    不正な行がある場合は ValueError を発生させる。
    """
    valid_buttons = set(BUTTON_MASKS.keys()) | {"LT", "RT"} | {f"BTN{i}" for i in range(1, 33)}
    commands = []
    for line_num, raw_line in enumerate(text.splitlines(), start=1):
        # '#' 以降はコメントとして無視
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        parts = line.split()
        cmd = parts[0].upper()
        if cmd == "WAIT":
            if len(parts) != 2:
                raise ValueError(f"Line {line_num}: Invalid WAIT format -> {raw_line}")
            try:
                sec = float(parts[1])
                if sec < 0 or not math.isfinite(sec):
                    raise ValueError
            except ValueError:
                raise ValueError(f"Line {line_num}: Invalid WAIT seconds -> {parts[1]}")
            commands.append((line_num, "WAIT", sec))
        elif cmd in ("PRESS", "RELEASE"):
            if len(parts) != 2:
                raise ValueError(f"Line {line_num}: Invalid {cmd} format -> {raw_line}")
            btn = parts[1].upper()
            if btn not in valid_buttons:
                raise ValueError(f"Line {line_num}: Unknown button -> {btn}")
            commands.append((line_num, cmd, btn))
        elif cmd in ("LSTICK", "RSTICK"):
            if len(parts) != 3:
                raise ValueError(f"Line {line_num}: Invalid {cmd} format (expected X Y) -> {raw_line}")
            try:
                x = float(parts[1])
                y = float(parts[2])
                if not (-1.0 <= x <= 1.0 and -1.0 <= y <= 1.0):
                    raise ValueError
            except ValueError:
                raise ValueError(f"Line {line_num}: {cmd} values must be between -1.0 and 1.0 -> {raw_line}")
            commands.append((line_num, cmd, (x, y)))
        else:
            raise ValueError(f"Line {line_num}: Unknown command -> {cmd}")
    return commands


# ==========================================
# Windows PnP デバイス制御（物理パッドと仮想パッドの1P自動入替用）
# ==========================================
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
DEBUG_LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "swap_debug.log")
_LAST_PNP_RC = {}  # instance_id -> 直近の pnputil 戻り値（50 = 再起動待ちで操作不可）


def _dbg(msg):
    """1P入替／復帰の診断ログを swap_debug.log に追記する（失敗しても無視、約200KBで切り詰め）。"""
    try:
        if os.path.exists(DEBUG_LOG_FILE) and os.path.getsize(DEBUG_LOG_FILE) > 200_000:
            os.remove(DEBUG_LOG_FILE)
        with open(DEBUG_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass
VIRTUAL_DEVICE_EXCLUSIONS = ("PID_028E", "VIGEM", "SYNTHETICGAMEPAD", "ROOT\\SYSTEM")
NON_GAMEPAD_IDS = ("PID_02F3",)  # Xbox共有ボタン/チャットパッド等のキーボード系I/Fを除外
NON_GAMEPAD_KEYWORDS = ("KEYBOARD", "キーボード", "AUDIO", "HEADSET", "MICROPHONE", "MOUSE", "マウス")


def is_admin():
    """管理者権限で実行されているかを返す。"""
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _enum_pnp_devices(*extra_args):
    """pnputil /enum-devices の出力をパースしてデバイス辞書のリストを返す。"""
    try:
        res = subprocess.run(
            ["pnputil", "/enum-devices", *extra_args],
            capture_output=True,
            text=True,
            encoding="cp932",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
    except OSError:
        return []

    devices = []
    cur = {}
    key_map = {
        "instance id": "instance_id",
        "インスタンス id": "instance_id",
        "device description": "description",
        "デバイスの説明": "description",
        "class name": "class_name",
        "クラス名": "class_name",
        "status": "status",
        "状態": "status",
    }
    for raw_line in res.stdout.splitlines():
        s = raw_line.strip()
        if not s:
            if cur.get("instance_id"):
                devices.append(cur)
            cur = {}
            continue
        if ":" in s:
            k, v = s.split(":", 1)
            norm = key_map.get(k.strip().lower())
            if norm:
                cur[norm] = v.strip()
    if cur.get("instance_id"):
        devices.append(cur)
    return devices


def _device_tier(instance_id, cls_up=""):
    """
    無効化時に優先する階層を数値化する（小さいほど先に試す＝安全にXInputだけ外せる）。
    1: HID 層の XINPUT 互換デバイス (親のUSB/GIP接続を切らずにXInputだけ外せるため最安全)
    2: &IG_ 付きの USB / Bluetooth インターフェース子デバイス
    3: XboxComposite / &IG_ なしの USB 本体親 (無効化するとGIP再接続に抜き差しが必要な場合があるため最終手段)
    4: 無線アダプター
    """
    iid_up = instance_id.upper()
    if "VID_045E&PID_02FE" in iid_up:
        return 4
    if iid_up.startswith("HID\\"):
        return 1
    if cls_up == "XBOXCOMPOSITE":
        return 3
    if iid_up.startswith(("USB\\", "BTH")):
        return 2 if "&IG_" in iid_up else 3
    return 2


def _classify_gamepad_device(dev):
    """デバイスが物理コントローラー本体('controller')か無線アダプター('adapter')かを判定する。"""
    iid = dev.get("instance_id", "")
    desc = dev.get("description", "")
    cls = dev.get("class_name", "")
    iid_up = iid.upper()
    desc_up = desc.upper()
    cls_up = cls.upper()

    if not iid_up:
        return None
    if any(ex in iid_up or ex in desc_up for ex in VIRTUAL_DEVICE_EXCLUSIONS):
        return None
    if any(ng in iid_up for ng in NON_GAMEPAD_IDS):
        return None
    if any(kw in desc_up or kw in cls_up for kw in NON_GAMEPAD_KEYWORDS):
        return None

    # Xbox Wireless Adapter for Windows (無線レシーバー)
    if "VID_045E&PID_02FE" in iid_up or "XBOX WIRELESS ADAPTER" in desc_up:
        return "adapter"

    # 物理コントローラー本体（無線/有線 Xbox、XInput、汎用ゲームコントローラー）
    if "VID_045E" in iid_up and (
        "&IG_" in iid_up
        or cls_up == "XBOXCOMPOSITE"
        or any(pid in iid_up for pid in ("PID_0B12", "PID_02FF", "PID_02EA", "PID_0B13", "PID_02FD"))
    ):
        return "controller"
    if "XINPUT" in desc_up or "GAME CONTROLLER" in desc_up or "ゲーム コントローラー" in desc_up:
        return "controller"

    return None


def find_physical_gamepad_devices():
    """
    現在接続・稼働中の物理ゲームパッドの Instance ID を階層順で返す。
    戻り値: (controller_ids, adapter_ids)
    """
    devices = _enum_pnp_devices("/connected")
    controllers = []
    adapters = []
    for dev in devices:
        status = dev.get("status", "").lower()
        if status and status not in ("started", "開始済み", "開始"):
            continue
        kind = _classify_gamepad_device(dev)
        if kind == "controller":
            cls_up = dev.get("class_name", "").upper()
            controllers.append((_device_tier(dev["instance_id"], cls_up), dev["instance_id"]))
        elif kind == "adapter":
            adapters.append(dev["instance_id"])

    # 最上位の親デバイス (tier 1) -> 子I/F (tier 2) -> HID孫 (tier 3) の順に並べる
    controllers.sort(key=lambda item: (item[0], item[1]))
    return [iid for _, iid in controllers], adapters


def _find_configflag_disabled_gamepads():
    """
    レジストリ上で CONFIGFLAG_DISABLED (0x1) が立ったまま幽霊化 (Disconnected) している
    物理コントローラーの Instance ID 一覧を返す（pnputil /problem に出ないケースの検出用）。
    """
    found = []
    for bus in ("USB", "HID"):
        base_path = f"SYSTEM\\CurrentControlSet\\Enum\\{bus}"
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base_path, 0, winreg.KEY_READ) as bus_key:
                hw_idx = 0
                while True:
                    try:
                        hw_name = winreg.EnumKey(bus_key, hw_idx)
                        hw_idx += 1
                    except OSError:
                        break
                    hw_up = hw_name.upper()
                    if "VID_045E" not in hw_up and "GAME" not in hw_up and "XINPUT" not in hw_up:
                        continue
                    try:
                        with winreg.OpenKey(bus_key, hw_name, 0, winreg.KEY_READ) as hw_key:
                            inst_idx = 0
                            while True:
                                try:
                                    inst_name = winreg.EnumKey(hw_key, inst_idx)
                                    inst_idx += 1
                                except OSError:
                                    break
                                try:
                                    with winreg.OpenKey(hw_key, inst_name, 0, winreg.KEY_READ) as inst_key:
                                        flags, _ = winreg.QueryValueEx(inst_key, "ConfigFlags")
                                        if not (isinstance(flags, int) and (flags & 0x1)):
                                            continue
                                        desc = ""
                                        cls = ""
                                        try:
                                            desc = str(winreg.QueryValueEx(inst_key, "DeviceDesc")[0])
                                        except OSError:
                                            pass
                                        try:
                                            cls = str(winreg.QueryValueEx(inst_key, "Class")[0])
                                        except OSError:
                                            pass
                                        iid = f"{bus}\\{hw_name}\\{inst_name}"
                                        dev = {"instance_id": iid, "description": desc, "class_name": cls}
                                        if _classify_gamepad_device(dev) in ("controller", "adapter"):
                                            found.append(iid)
                                except OSError:
                                    continue
                    except OSError:
                        continue
        except OSError:
            continue
    return found


def _clear_phantom_disabled_flag(instance_id):
    """
    Disconnected 状態で pnputil /enable-device が rc=1167 になるデバイスに対し、
    CfgMgr32 API で CONFIGFLAG_DISABLED (0x1) を解除する（要管理者権限）。
    """
    cleared = False
    try:
        cfg = ctypes.windll.CfgMgr32
        cfg.CM_Locate_DevNodeW.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.LPCWSTR, wintypes.ULONG]
        cfg.CM_Locate_DevNodeW.restype = wintypes.DWORD
        cfg.CM_Get_DevNode_Registry_PropertyW.argtypes = [
            wintypes.DWORD, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG),
            ctypes.c_void_p, ctypes.POINTER(wintypes.ULONG), wintypes.ULONG,
        ]
        cfg.CM_Get_DevNode_Registry_PropertyW.restype = wintypes.DWORD
        cfg.CM_Set_DevNode_Registry_PropertyW.argtypes = [
            wintypes.DWORD, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, wintypes.ULONG,
        ]
        cfg.CM_Set_DevNode_Registry_PropertyW.restype = wintypes.DWORD
        cfg.CM_Enable_DevNode.argtypes = [wintypes.DWORD, wintypes.ULONG]
        cfg.CM_Enable_DevNode.restype = wintypes.DWORD

        devinst = wintypes.DWORD(0)
        # CM_LOCATE_DEVNODE_PHANTOM = 1
        if cfg.CM_Locate_DevNodeW(ctypes.byref(devinst), instance_id, 1) == 0:
            reg_type = wintypes.ULONG(0)
            val = wintypes.DWORD(0)
            size = wintypes.ULONG(ctypes.sizeof(val))
            # CM_DRP_CONFIGFLAGS = 0x0B
            if cfg.CM_Get_DevNode_Registry_PropertyW(
                devinst, 0x0B, ctypes.byref(reg_type), ctypes.byref(val), ctypes.byref(size), 0
            ) == 0 and (val.value & 0x1):
                new_val = wintypes.DWORD(val.value & ~0x1)
                cr = cfg.CM_Set_DevNode_Registry_PropertyW(
                    devinst, 0x0B, ctypes.byref(new_val), ctypes.sizeof(new_val), 0
                )
                _dbg(f"CM_Set_DevNode_Registry_PropertyW({instance_id}) -> cr={cr}")
                if cr == 0:
                    cleared = True
            cfg.CM_Enable_DevNode(devinst, 0)
    except Exception as e:
        _dbg(f"_clear_phantom_disabled_flag CfgMgr32 error: {e}")

    if not cleared:
        try:
            reg_path = f"SYSTEM\\CurrentControlSet\\Enum\\{instance_id}"
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE, reg_path, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE
            ) as k:
                flags, rtype = winreg.QueryValueEx(k, "ConfigFlags")
                if isinstance(flags, int) and (flags & 0x1):
                    winreg.SetValueEx(k, "ConfigFlags", 0, rtype, flags & ~0x1)
                    cleared = True
                    _dbg(f"winreg cleared ConfigFlags on {instance_id}")
        except OSError:
            pass
    return cleared


def find_disabled_gamepad_devices():
    """無効化されている物理コントローラー／無線アダプターの Instance ID 一覧を上位→下位順で返す。"""
    devices = _enum_pnp_devices("/problem")
    seen = set()
    result = []
    for dev in devices:
        kind = _classify_gamepad_device(dev)
        if kind in ("controller", "adapter"):
            iid = dev["instance_id"]
            seen.add(iid.upper())
            cls_up = dev.get("class_name", "").upper()
            result.append((_device_tier(iid, cls_up), iid))
    for iid in _find_configflag_disabled_gamepads():
        if iid.upper() not in seen:
            seen.add(iid.upper())
            result.append((_device_tier(iid), iid))
    result.sort(key=lambda item: (item[0], item[1]))
    return [iid for _, iid in result]


def set_pnp_device_enabled(instance_id, enable=True):
    """pnputil でデバイスの有効化／無効化を行う（要管理者権限）。"""
    cleared_phantom = _clear_phantom_disabled_flag(instance_id) if enable else False
    action = "/enable-device" if enable else "/disable-device"
    try:
        res = subprocess.run(
            ["pnputil", action, instance_id],
            capture_output=True,
            text=True,
            encoding="cp932",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
        out = (res.stdout + res.stderr).strip()
        # 3010 = 成功したが再起動推奨。有効化時に幽霊ノードのフラグ解除が成功していた場合も成功扱い
        ok = res.returncode in (0, 3010) or (enable and cleared_phantom)
        _LAST_PNP_RC[instance_id] = res.returncode
        _dbg(f"pnputil {action} {instance_id} -> rc={res.returncode} cleared_phantom={cleared_phantom} {out[:100]!r}")
        return ok, out
    except OSError as e:
        _dbg(f"pnputil {action} {instance_id} -> OSError {e}")
        return cleared_phantom, str(e)


def restart_pnp_device(instance_id):
    """pnputil /restart-device でデバイスを再起動する（要管理者権限）。"""
    try:
        res = subprocess.run(
            ["pnputil", "/restart-device", instance_id],
            capture_output=True,
            text=True,
            encoding="cp932",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
        )
        return res.returncode == 0, (res.stdout + res.stderr).strip()
    except OSError as e:
        return False, str(e)


STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "window_state.json")
FONT_SIZE_MIN = 8
FONT_SIZE_MAX = 18
FONT_SIZE_DEFAULT = 9
LAYOUT_VERSION = 2


class GamepadMacroApp:
    def __init__(self, root):
        self.root = root
        self.is_admin_user = is_admin()
        self.lang = "ja"
        self.dark_mode_var = tk.BooleanVar(value=False)
        self.font_size = FONT_SIZE_DEFAULT
        self.editor_visible = True
        self.is_mini_mode = False
        self.mini_win = None
        self._mini_pos = None
        self._mini_drag_offset = (0, 0)
        self._was_zoomed_before_mini = False
        self._saved_wide_width = 1260
        self._editor_extra_width = 560
        self._loaded_geom = (False, None)
        self._loaded_zoomed = False
        try:
            self._ui_font_family = tkfont.nametofont("TkDefaultFont").actual("family") or "Meiryo UI"
        except Exception:
            self._ui_font_family = "Meiryo UI"

        self.root.geometry("1260x510")
        self.root.minsize(640, 460)

        self.is_recording = False
        self.is_playing = False
        self.is_paused = False
        self._is_restoring = False
        self._in_countdown = False
        self._drain_after_id = None
        self._poll_after_id = None
        self._loop_lock = threading.Lock()
        self._live_loop_enabled = False
        self._live_loop_remaining = 0
        self._live_completed_loops = 0
        self._updating_loop_var = False
        self.stop_event = threading.Event()
        self.pause_event = threading.Event()
        self._closing_event = threading.Event()
        self._closed_normally = False  # _on_close で復帰済みなら atexit 側の二重復帰を省く
        self._device_swap_event = threading.Event()
        self._play_progress = None
        self._highlight_lock = threading.Lock()
        self._pending_highlight = None
        self.current_file = os.path.join(os.getcwd(), "macro_record.txt")
        self._last_normal_geometry = "1260x510"
        self._saved_content = MACRO_HEADER + "\n"

        self.gamepad_out = None
        self.vgamepad_error = None
        self._virtual_xinput_slot = None
        self._last_active_xinput_mask = -1
        self.disabled_device_ids = []
        self._device_lock = threading.Lock()
        self._vgamepad_lock = threading.RLock()
        self._ui_queue = queue.Queue()
        self._active_worker = None
        self._keep_awake_flag = True
        self._passthrough_enabled = False
        self._passthrough_port = 0
        self._passthrough_mode = "AUTO"

        # バックグラウンドのホットキー監視用スレッドセーフ設定
        self._hk_lock = threading.Lock()
        self._hk_enabled = True
        self._hk_play_vk = HOTKEY_VKS["F9"]
        self._hk_rec_vk = HOTKEY_VKS["F10"]
        self._hk_pause_vk = HOTKEY_VKS["F11"]

        self.style = ttk.Style(self.root)
        try:
            self.style.theme_use("clam")
        except Exception:
            pass

        self._build_ui()
        self._load_window_state()
        self._apply_language()
        self._apply_theme()
        self._apply_font_size(initial=True)
        self._sync_hotkey_config()
        self._update_duration_label()
        self._update_window_title()

        self.root.bind("<Configure>", self._on_window_configure)
        self._init_vgamepad()
        self._drain_ui_queue()
        self._poll_controller_status()
        self._on_toggle_keep_awake()
        self._sync_passthrough_config()
        threading.Thread(target=self._keepalive_worker, daemon=True).start()
        threading.Thread(target=self._hotkey_worker, daemon=True).start()
        threading.Thread(target=self._passthrough_worker, daemon=True).start()
        threading.Thread(target=self._check_disabled_pads_on_startup, daemon=True).start()

        # 異常終了時も含め、無効化した物理パッドを必ず元に戻す
        atexit.register(self._atexit_restore)
        atexit.register(lambda: set_system_keep_awake(False))
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _t(self, key, **kwargs):
        return tr(self.lang, key, **kwargs)

    def _is_dirty(self):
        try:
            return self.text_area.get("1.0", "end-1c") != self._saved_content
        except Exception:
            return False

    def _mark_saved(self):
        self._saved_content = self.text_area.get("1.0", "end-1c")
        self._update_window_title()

    def _update_window_title(self):
        tag = self._t("admin_tag") if self.is_admin_user else self._t("user_tag")
        dirty = " *" if self._is_dirty() else ""
        self.root.title(self._t("app_title") + tag + dirty)

    def _apply_theme(self):
        dark = bool(self.dark_mode_var.get())
        if dark:
            bg = "#1e1e1e"
            panel = "#252526"
            field = "#2d2d30"
            fg = "#e6e6e6"
            muted = "#aaaaaa"
            border = "#3e3e42"
            btn_bg = "#333337"
            btn_active = "#44444a"
            sel_bg = "#264f78"
            hl_bg = "#665200"
            hl_fg = "#ffffff"
        else:
            bg = "#f0f0f0"
            panel = "#f0f0f0"
            field = "#ffffff"
            fg = "#111111"
            muted = "#555555"
            border = "#c8c8c8"
            btn_bg = "#e4e4e4"
            btn_active = "#d4d4d4"
            sel_bg = "#cce8ff"
            hl_bg = "#ffe066"
            hl_fg = "#000000"

        self.root.configure(bg=bg)
        self.style.configure(".", background=panel, foreground=fg, bordercolor=border)
        self.style.configure("TFrame", background=panel)
        self.style.configure("TLabel", background=panel, foreground=fg)
        self.style.configure("Muted.TLabel", background=panel, foreground=muted)
        self.style.configure("TLabelframe", background=panel, foreground=fg, bordercolor=border)
        self.style.configure("TLabelframe.Label", background=panel, foreground=fg)
        self.style.configure("TCheckbutton", background=panel, foreground=fg)
        self.style.map("TCheckbutton", background=[("active", panel)], foreground=[("disabled", muted)])
        self.style.configure("TButton", background=btn_bg, foreground=fg, bordercolor=border)
        self.style.map(
            "TButton",
            background=[("active", btn_active), ("disabled", panel)],
            foreground=[("disabled", muted)],
        )
        self.style.configure(
            "TCombobox",
            fieldbackground=field,
            background=btn_bg,
            foreground=fg,
            arrowcolor=fg,
            bordercolor=border,
        )
        self.style.map(
            "TCombobox",
            fieldbackground=[("readonly", field), ("disabled", panel)],
            foreground=[("readonly", fg), ("disabled", muted)],
        )
        self.style.configure(
            "TSpinbox",
            fieldbackground=field,
            background=btn_bg,
            foreground=fg,
            arrowcolor=fg,
            bordercolor=border,
        )
        self.style.map(
            "TSpinbox",
            fieldbackground=[("disabled", panel)],
            foreground=[("disabled", muted)],
        )
        self.style.configure("Vertical.TScrollbar", background=btn_bg, troughcolor=bg, arrowcolor=fg)

        self.text_area.configure(
            bg=field,
            fg=fg,
            insertbackground=fg,
            selectbackground=sel_bg,
            selectforeground=fg,
        )
        self.text_area.tag_configure(
            "current_line",
            background=hl_bg,
            foreground=hl_fg,
            font=("Consolas", self.font_size + 1, "bold"),
        )
        if not self.is_playing and not self.is_recording:
            self.state_label.config(foreground=muted)
        set_dark_titlebar(self.root, dark)
        self._sync_mini_ui()

    def _min_editor_width(self, sz=None):
        s = self.font_size if sz is None else sz
        return max(420, int(s * 44))

    def _measure_left_pane(self):
        """file_label の折り返し幅を調整しつつ左ペインの必要サイズ (width, height) を計測する。"""
        self.file_label.config(wraplength=360)
        self.root.update_idletasks()
        req_w = self.left_pane.winfo_reqwidth()
        self.file_label.config(wraplength=max(360, req_w - 36))
        self.root.update_idletasks()
        return self.left_pane.winfo_reqwidth(), self.left_pane.winfo_reqheight()

    def _update_layout_bounds(self):
        """現在の表示モード・言語・フォントサイズに合わせて minsize とウィンドウサイズを更新する。"""
        if not hasattr(self, "left_pane"):
            return
        left_w, left_h = self._measure_left_pane()
        min_w = left_w + self._min_editor_width() if self.editor_visible else left_w
        min_h = left_h
        self.root.minsize(min_w, min_h)
        if self.root.state() == "normal":
            cur_w = self.root.winfo_width()
            cur_h = self.root.winfo_height()
            if not self.editor_visible:
                if cur_w != left_w or cur_h < min_h:
                    self.root.geometry(f"{left_w}x{max(cur_h, min_h)}")
            elif cur_w < min_w or cur_h < min_h:
                self.root.geometry(f"{max(cur_w, min_w)}x{max(cur_h, min_h)}")

    def adjust_font_size(self, delta):
        """GUIとボタンのフォントサイズを delta だけ増減する。"""
        new_sz = max(FONT_SIZE_MIN, min(FONT_SIZE_MAX, self.font_size + delta))
        if new_sz != self.font_size or self.font_size_var.get() != str(new_sz):
            self.font_size_var.set(str(new_sz))
            self._apply_font_size(new_size=new_sz)

    def _on_font_spin_changed(self, _event=None):
        raw = self.font_size_var.get().strip()
        try:
            val = int(raw)
        except ValueError:
            self.font_size_var.set(str(self.font_size))
            return
        val = max(FONT_SIZE_MIN, min(FONT_SIZE_MAX, val))
        if str(val) != raw:
            self.font_size_var.set(str(val))
        if val != self.font_size:
            self._apply_font_size(new_size=val)

    def _apply_font_size(self, new_size=None, initial=False):
        """GUI全体（ラベル・ボタン・入力欄・エディタ）のフォントサイズを一括反映する。"""
        old_sz = self.font_size
        old_left_w, old_left_h = (0, 0)
        cur_w, cur_h = (0, 0)
        is_normal = (not initial) and (self.root.state() == "normal")
        if is_normal:
            old_left_w, old_left_h = self._measure_left_pane()
            cur_w = self.root.winfo_width()
            cur_h = self.root.winfo_height()

        if new_size is not None:
            self.font_size = max(FONT_SIZE_MIN, min(FONT_SIZE_MAX, int(new_size)))
        sz = self.font_size
        self.font_size_var.set(str(sz))

        fam = self._ui_font_family
        ui_font = (fam, sz)
        ui_bold = (fam, sz, "bold")
        btn_bold = ("Meiryo", sz, "bold")
        mono_font = ("Consolas", sz + 1)
        mono_bold = ("Consolas", sz + 1, "bold")

        for named in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            try:
                tkfont.nametofont(named).configure(size=sz)
            except Exception:
                pass

        self.style.configure(".", font=ui_font)
        self.style.configure("TLabel", font=ui_font)
        self.style.configure("Muted.TLabel", font=ui_font)
        self.style.configure("TLabelframe.Label", font=ui_bold)
        self.style.configure("TCheckbutton", font=ui_font)
        self.style.configure("TButton", font=ui_font, padding=(6, 3))
        self.style.configure("TCombobox", font=ui_font)
        self.style.configure("TSpinbox", font=ui_font)
        self.root.option_add("*TCombobox*Listbox.font", ui_font)

        self.conn_label.config(font=btn_bold)
        for btn in self._action_tk_buttons:
            btn.config(font=btn_bold)
        for combo in self._all_comboboxes:
            combo.config(font=ui_font)
        for spin in self._all_spinboxes:
            spin.config(font=ui_font)

        self.text_area.config(font=mono_font)
        self.text_area.tag_configure("current_line", font=mono_bold)
        self._sync_mini_ui()

        # 右ペインの表示状態を反映
        if self.editor_visible:
            self.left_pane.pack_configure(fill="y", expand=False)
            if not self.editor_frame.winfo_ismapped() and self.editor_frame.winfo_manager() != "pack":
                self.editor_frame.pack(side="left", fill="both", expand=True, padx=(0, 10), pady=(6, 10))
            self.btn_toggle_editor.config(text=self._t("btn_hide_editor"))
        else:
            if self.editor_frame.winfo_manager() == "pack":
                self.editor_frame.pack_forget()
            self.left_pane.pack_configure(fill="both", expand=True)
            self.btn_toggle_editor.config(text=self._t("btn_show_editor"))

        left_w, left_h = self._measure_left_pane()
        min_ed_w = self._min_editor_width(sz)
        min_w = left_w + min_ed_w if self.editor_visible else left_w
        min_h = left_h
        self.root.minsize(min_w, min_h)

        if initial:
            is_v2, geom = self._loaded_geom
            pos_suffix = ""
            parsed_w, parsed_h = (0, 0)
            if isinstance(geom, str) and geom:
                m = re.match(r"^(\d+)x(\d+)([+-]\d+[+-]\d+)?$", geom.strip())
                if m:
                    parsed_w = int(m.group(1))
                    parsed_h = int(m.group(2))
                    pos_suffix = m.group(3) or ""
            if is_v2 and parsed_w > 0 and parsed_h > 0:
                target_w = max(parsed_w, min_w) if self.editor_visible else left_w
                target_h = max(parsed_h, min_h)
            else:
                default_ed_w = max(min_ed_w, self._editor_extra_width)
                target_w = left_w + default_ed_w if self.editor_visible else left_w
                target_h = max(min_h, left_h + 12)
            screen_w = self.root.winfo_screenwidth()
            if screen_w > min_w + 40:
                target_w = min(target_w, screen_w - 20)
            final_geom = f"{target_w}x{target_h}{pos_suffix}"
            try:
                self.root.geometry(final_geom)
                self._last_normal_geometry = final_geom
            except Exception:
                pass
            if self.editor_visible:
                self._saved_wide_width = max(target_w, min_w)
            if self._loaded_zoomed:
                try:
                    self.root.state("zoomed")
                except Exception:
                    pass
        elif is_normal:
            extra_h = max(0, cur_h - old_left_h) if old_left_h > 0 else 0
            target_h = min_h + extra_h
            screen_h = self.root.winfo_screenheight()
            if screen_h > min_h + 80:
                target_h = min(target_h, screen_h - 60)
            if self.editor_visible:
                old_ed_w = max(self._min_editor_width(old_sz), cur_w - old_left_w)
                target_w = max(min_w, left_w + old_ed_w)
                screen_w = self.root.winfo_screenwidth()
                if screen_w > min_w + 40:
                    target_w = min(target_w, screen_w - 20)
                self._saved_wide_width = target_w
                self._editor_extra_width = max(min_ed_w, target_w - left_w)
            else:
                target_w = left_w
            self.root.geometry(f"{target_w}x{target_h}")

    def _dialog_parent(self):
        if self.is_mini_mode and self.mini_win is not None and self.mini_win.winfo_exists():
            return self.mini_win
        return self.root

    def _format_mini_loop_remaining(self):
        if self.is_playing:
            with self._loop_lock:
                live_en = self._live_loop_enabled
                live_rem = self._live_loop_remaining
            if live_en:
                rem_str = "∞" if live_rem == 0 else str(live_rem)
            else:
                rem_str = "1"
            return self._t("mini_loop_rem", rem=rem_str)

        if self.loop_var.get():
            raw = self.loop_count_var.get().strip()
            try:
                cnt = int(raw)
            except ValueError:
                cnt = -1
            if cnt == 0:
                rem_str = "∞"
            elif cnt > 0:
                rem_str = str(cnt)
            else:
                rem_str = "-"
        else:
            rem_str = "0"
        return self._t("mini_loop_rem", rem=rem_str)

    def _update_mini_loop_label(self):
        if self.mini_win is not None and self.mini_win.winfo_exists():
            self.mini_loop_label.config(text=self._format_mini_loop_remaining())

    def _sync_mini_buttons(self):
        if self.mini_win is None or not self.mini_win.winfo_exists():
            return
        running = bool(self.is_playing or self.is_recording)
        self.mini_btn_play.config(
            text=self._t("mini_btn_play"),
            state="disabled" if running else "normal",
            bg="#1e5e30" if running else "#28a745",
        )
        if running and self.is_paused:
            self.mini_btn_pause.config(
                text=self._t("btn_resume"),
                state="normal",
                bg="#17a2b8",
                activebackground="#138496",
            )
        else:
            self.mini_btn_pause.config(
                text=self._t("btn_pause"),
                state="normal" if running else "disabled",
                bg="#d97706" if running else "#6e4e1e",
                activebackground="#b45309",
            )
        self.mini_btn_stop.config(
            text=self._t("mini_btn_stop"),
            state="normal" if running else "disabled",
            bg="#d9534f" if running else "#5a6268",
            activebackground="#c9302c",
        )
        adj_state = "disabled" if self.is_recording else "normal"
        for btn in self._mini_adj_buttons:
            btn.config(state=adj_state)
        self.mini_btn_exit.config(text=self._t("mini_btn_exit"))

    def _sync_mini_ui(self):
        if self.mini_win is None or not self.mini_win.winfo_exists():
            return
        dark = bool(self.dark_mode_var.get())
        if dark:
            border = "#52525b"
            panel = "#252526"
            fg = "#e6e6e6"
            muted = "#9ca3af"
            exit_bg = "#3a3a40"
            exit_active = "#4e4e56"
        else:
            border = "#9ca3af"
            panel = "#f3f4f6"
            fg = "#111111"
            muted = "#6b7280"
            exit_bg = "#dcdce0"
            exit_active = "#c8c8ce"

        sz = self.font_size
        btn_font = ("Meiryo", sz, "bold")
        lbl_font = (self._ui_font_family, sz, "bold")
        sub_font = (self._ui_font_family, sz)

        self.mini_outer.config(bg=border)
        self.mini_inner.config(bg=panel)
        self.mini_grip.config(bg=panel, fg=muted, font=btn_font)
        self.mini_loop_label.config(bg=panel, fg=fg, font=lbl_font)
        self.mini_btn_play.config(font=btn_font)
        self.mini_btn_pause.config(font=btn_font)
        self.mini_btn_stop.config(font=btn_font)
        for btn in self._mini_adj_buttons:
            btn.config(
                bg=exit_bg,
                fg=fg,
                activebackground=exit_active,
                activeforeground=fg,
                disabledforeground=muted,
                font=sub_font,
            )
        self.mini_btn_exit.config(
            bg=exit_bg,
            fg=fg,
            activebackground=exit_active,
            activeforeground=fg,
            font=sub_font,
        )
        self._sync_mini_buttons()
        self._update_mini_loop_label()

    def _on_mini_drag_start(self, event):
        if self.mini_win is None:
            return
        self._mini_drag_offset = (
            event.x_root - self.mini_win.winfo_x(),
            event.y_root - self.mini_win.winfo_y(),
        )

    def _on_mini_drag_motion(self, event):
        if self.mini_win is None:
            return
        dx, dy = self._mini_drag_offset
        nx = event.x_root - dx
        ny = event.y_root - dy
        vx, vy, vw, vh = get_virtual_screen_bounds(self.root)
        mw = max(60, self.mini_win.winfo_width())
        mh = max(24, self.mini_win.winfo_height())
        nx = max(vx - mw + 48, min(nx, vx + vw - 48))
        ny = max(vy, min(ny, vy + vh - mh))
        self._mini_pos = (nx, ny)
        self.mini_win.geometry(f"+{nx}+{ny}")

    def enter_mini_mode(self):
        """最前面・タイトルバーなしのフロート表示ミニモードへ切り替える。"""
        if self.is_mini_mode:
            return

        cur_state = self.root.state()
        self._was_zoomed_before_mini = cur_state == "zoomed"
        if cur_state == "normal":
            self._last_normal_geometry = self.root.geometry()
            if self.editor_visible:
                left_w, _ = self._measure_left_pane()
                cur_w = self.root.winfo_width()
                if cur_w >= left_w + 100:
                    self._saved_wide_width = cur_w
                    self._editor_extra_width = max(self._min_editor_width(), cur_w - left_w)
        root_x = self.root.winfo_x()
        root_y = self.root.winfo_y()

        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.protocol("WM_DELETE_WINDOW", self.exit_mini_mode)

        self.mini_outer = tk.Frame(win, bd=0)
        self.mini_outer.pack(fill="both", expand=True)
        self.mini_inner = tk.Frame(self.mini_outer, bd=0, padx=6, pady=5)
        self.mini_inner.pack(fill="both", expand=True, padx=1, pady=1)

        self.mini_grip = tk.Label(self.mini_inner, text="⠿", cursor="fleur", padx=3)
        self.mini_grip.pack(side="left", padx=(0, 3))

        self.mini_btn_play = tk.Button(
            self.mini_inner,
            fg="white",
            activebackground="#218838",
            activeforeground="white",
            disabledforeground="#cccccc",
            relief="flat",
            bd=0,
            padx=9,
            pady=3,
            cursor="hand2",
            command=self.start_playing,
        )
        self.mini_btn_play.pack(side="left", padx=(0, 4))

        self.mini_btn_pause = tk.Button(
            self.mini_inner,
            fg="white",
            activeforeground="white",
            disabledforeground="#cccccc",
            relief="flat",
            bd=0,
            padx=9,
            pady=3,
            cursor="hand2",
            command=self.toggle_pause,
        )
        self.mini_btn_pause.pack(side="left", padx=(0, 4))

        self.mini_btn_stop = tk.Button(
            self.mini_inner,
            fg="white",
            activeforeground="white",
            disabledforeground="#cccccc",
            relief="flat",
            bd=0,
            padx=9,
            pady=3,
            cursor="hand2",
            command=self.stop_all,
        )
        self.mini_btn_stop.pack(side="left", padx=(0, 8))

        self.mini_loop_label = tk.Label(self.mini_inner, text="", cursor="fleur", padx=4)
        self.mini_loop_label.pack(side="left", padx=(0, 4))

        self._mini_adj_buttons = []
        for idx_b, (lbl_b, delta_b) in enumerate((("-10", -10), ("-1", -1), ("+1", 1), ("+10", 10))):
            b = tk.Button(
                self.mini_inner,
                text=lbl_b,
                relief="flat",
                bd=0,
                padx=6,
                pady=3,
                cursor="hand2",
                command=lambda d=delta_b: self.adjust_loop_count(d),
            )
            b.pack(side="left", padx=(0, 8 if idx_b == 3 else 2))
            self._mini_adj_buttons.append(b)

        self.mini_btn_exit = tk.Button(
            self.mini_inner,
            relief="flat",
            bd=0,
            padx=9,
            pady=3,
            cursor="hand2",
            command=self.exit_mini_mode,
        )
        self.mini_btn_exit.pack(side="left")

        for drag_widget in (self.mini_outer, self.mini_inner, self.mini_grip, self.mini_loop_label):
            drag_widget.bind("<ButtonPress-1>", self._on_mini_drag_start)
            drag_widget.bind("<B1-Motion>", self._on_mini_drag_motion)

        self.mini_win = win
        self.is_mini_mode = True
        self._sync_mini_ui()

        win.update_idletasks()
        mw = win.winfo_reqwidth()
        mh = win.winfo_reqheight()
        if self._mini_pos is not None:
            mx, my = self._mini_pos
        else:
            mx, my = max(12, root_x + 20), max(12, root_y + 20)
        vx, vy, vw, vh = get_virtual_screen_bounds(self.root)
        mx = max(vx, min(int(mx), max(vx, vx + vw - mw)))
        my = max(vy, min(int(my), max(vy, vy + vh - mh)))
        self._mini_pos = (mx, my)
        win.geometry(f"+{mx}+{my}")

        self.root.withdraw()
        win.deiconify()
        win.lift()
        win.attributes("-topmost", True)

    def exit_mini_mode(self):
        """ミニモードを終了して元の通常ウィンドウ表示へ戻す。"""
        if not self.is_mini_mode:
            return
        if self.mini_win is not None:
            try:
                if self.mini_win.winfo_exists():
                    self._mini_pos = (self.mini_win.winfo_x(), self.mini_win.winfo_y())
                    self.mini_win.destroy()
            except Exception:
                pass
            self.mini_win = None
        self.is_mini_mode = False

        self.root.deiconify()
        if self._was_zoomed_before_mini:
            try:
                self.root.state("zoomed")
            except Exception:
                pass
        set_dark_titlebar(self.root, bool(self.dark_mode_var.get()))
        self.root.lift()
        try:
            self.root.focus_force()
        except Exception:
            pass

    def toggle_editor_pane(self):
        """右側の記録内容プレビュー・編集ペインの表示／非表示を切り替え、ウィンドウ幅を連動させる。"""
        was_zoomed = self.root.state() == "zoomed"
        if was_zoomed:
            self.root.state("normal")
            self.root.update_idletasks()

        cur_w = self.root.winfo_width()
        cur_h = self.root.winfo_height()
        pos_x = self.root.winfo_x()
        pos_y = self.root.winfo_y()
        if was_zoomed:
            m = re.match(r"^(\d+)x(\d+)([+-]\d+)([+-]\d+)$", self._last_normal_geometry or "")
            if m:
                cur_w, cur_h = int(m.group(1)), int(m.group(2))
                pos_x, pos_y = int(m.group(3)), int(m.group(4))
            else:
                pos_x, pos_y = max(0, pos_x), max(0, pos_y)
        left_w, left_h = self._measure_left_pane()
        min_ed_w = self._min_editor_width()

        if self.editor_visible:
            if cur_w >= left_w + 100:
                self._saved_wide_width = cur_w
                self._editor_extra_width = max(min_ed_w, cur_w - left_w)
            self.editor_visible = False
            self.editor_frame.pack_forget()
            self.left_pane.pack_configure(fill="both", expand=True)
            self.btn_toggle_editor.config(text=self._t("btn_show_editor"))
            left_w, left_h = self._measure_left_pane()
            new_h = max(cur_h, left_h)
            self.root.minsize(left_w, left_h)
            self.root.geometry(f"{left_w}x{new_h}+{pos_x}+{pos_y}")
        else:
            self.editor_visible = True
            self.left_pane.pack_configure(fill="y", expand=False)
            self.editor_frame.pack(side="left", fill="both", expand=True, padx=(0, 10), pady=(6, 10))
            self.btn_toggle_editor.config(text=self._t("btn_hide_editor"))
            left_w, left_h = self._measure_left_pane()
            min_wide_w = left_w + min_ed_w
            target_w = max(min_wide_w, self._saved_wide_width, left_w + self._editor_extra_width)
            screen_w = self.root.winfo_screenwidth()
            if screen_w > min_wide_w + 40:
                target_w = min(target_w, screen_w - 20)
            new_h = max(cur_h, left_h)
            self.root.minsize(min_wide_w, left_h)
            self.root.geometry(f"{target_w}x{new_h}+{pos_x}+{pos_y}")

    def _on_language_selected(self, _event=None):
        label = self.lang_combo_var.get()
        code = LANG_LABEL_TO_CODE.get(label, "ja")
        if code != self.lang:
            self.lang = code
            self._apply_language()

    def _apply_language(self):
        self._update_window_title()
        self.lbl_lang.config(text=self._t("lang_label"))
        self.lbl_font_size.config(text=self._t("font_size_label"))
        self.chk_dark.config(text=self._t("dark_mode"))
        self.btn_mini_mode.config(text=self._t("btn_mini_mode"))
        self.btn_toggle_editor.config(
            text=self._t("btn_hide_editor") if self.editor_visible else self._t("btn_show_editor")
        )
        self.status_frame.config(text=self._t("status_frame"))
        self.lbl_port.config(text=self._t("port_label"))
        self.lbl_mode.config(text=self._t("mode_label"))
        self.chk_keep_awake.config(text=self._t("keep_awake"))

        self.ctrl_frame.config(text=self._t("ctrl_frame"))
        self.btn_record.config(text=self._t("btn_record"))
        self.btn_stop.config(text=self._t("btn_stop"))
        self.btn_play.config(text=self._t("btn_play"))
        self.btn_pause.config(text=self._t("btn_resume") if self.is_paused else self._t("btn_pause"))
        self.chk_loop.config(text=self._t("loop_play"))
        self.lbl_loop_count.config(text=self._t("loop_count_label"))
        self.lbl_countdown.config(text=self._t("countdown_label"))
        self.chk_wait_first.config(text=self._t("wait_first"))
        self.chk_record_sticks.config(text=self._t("record_sticks"))
        self.chk_passthrough.config(text=self._t("passthrough_enable"))
        self.chk_auto_swap.config(text=self._t("auto_swap"))
        self.btn_restore_pad.config(text=self._t("btn_restore_pad"))
        self.chk_jitter.config(text=self._t("jitter_enable"))
        self.lbl_jitter_ms.config(text=self._t("jitter_ms_label"))
        self.chk_hotkey.config(text=self._t("hotkey_enable"))
        self.lbl_hk_play.config(text=self._t("hk_play_label"))
        self.lbl_hk_rec.config(text=self._t("hk_rec_label"))
        self.lbl_hk_pause.config(text=self._t("hk_pause_label"))

        self.file_frame.config(text=self._t("file_frame"))
        self.btn_open.config(text=self._t("btn_open"))
        self.btn_save.config(text=self._t("btn_save"))
        self.btn_save_as.config(text=self._t("btn_save_as"))
        self.btn_notepad.config(text=self._t("btn_notepad"))
        self.file_label.config(text=self._t("current_file", path=self.current_file))

        self.editor_frame.config(text=self._t("editor_frame"))
        self.chk_auto_scroll.config(text=self._t("auto_scroll"))
        self.lbl_bulk_wait.config(text=self._t("bulk_wait_label"))

        if self.is_paused:
            self._refresh_pause_status_label()
        elif not self.is_playing and not self.is_recording:
            self.state_label.config(text=self._t("idle"))
        self._update_duration_label()
        self._sync_mini_ui()
        self._update_layout_bounds()

    def _sync_hotkey_config(self, _event=None):
        with self._hk_lock:
            self._hk_enabled = bool(self.hotkey_var.get())
            self._hk_play_vk = HOTKEY_VKS.get(self.hk_play_var.get(), 0)
            self._hk_rec_vk = HOTKEY_VKS.get(self.hk_rec_var.get(), 0)
            self._hk_pause_vk = HOTKEY_VKS.get(self.hk_pause_var.get(), 0)
            # 同じキーが複数アクションに割り当てられた場合は先勝ち（再生→記録→一時停止）とし、重複側を無効化する
            if self._hk_rec_vk and self._hk_rec_vk == self._hk_play_vk:
                self._hk_rec_vk = 0
            if self._hk_pause_vk and self._hk_pause_vk in (self._hk_play_vk, self._hk_rec_vk):
                self._hk_pause_vk = 0
        state = "readonly" if self.hotkey_var.get() else "disabled"
        if not (self.is_playing or self.is_recording):
            self.hk_play_combo.config(state=state)
            self.hk_rec_combo.config(state=state)
            self.hk_pause_combo.config(state=state)

    def _hotkey_worker(self):
        """バックグラウンドでグローバルホットキーの押下エッジを監視する。"""
        prev_play = False
        prev_rec = False
        prev_pause = False
        while not self._closing_event.wait(0.03):
            with self._hk_lock:
                enabled = self._hk_enabled
                play_vk = self._hk_play_vk
                rec_vk = self._hk_rec_vk
                pause_vk = self._hk_pause_vk
            if not enabled:
                prev_play = False
                prev_rec = False
                prev_pause = False
                continue
            cur_play = is_vk_pressed(play_vk)
            cur_rec = is_vk_pressed(rec_vk)
            cur_pause = is_vk_pressed(pause_vk)
            if cur_play and not prev_play:
                self._post_ui(self._on_hotkey_play)
            elif cur_rec and not prev_rec:
                self._post_ui(self._on_hotkey_record)
            elif cur_pause and not prev_pause:
                self._post_ui(self._on_hotkey_pause)
            prev_play = cur_play
            prev_rec = cur_rec
            prev_pause = cur_pause

    def _on_hotkey_play(self):
        if self.is_playing:
            self.stop_all()
        elif not self.is_recording:
            self.start_playing()

    def _on_hotkey_record(self):
        if self.is_recording:
            self.stop_all()
        elif not self.is_playing:
            self.start_recording()

    def _on_hotkey_pause(self):
        if self.is_playing or self.is_recording:
            self.toggle_pause()

    def _check_disabled_pads_on_startup(self):
        """起動時に無効化されたままの物理パッドが残っていないか確認し、あれば復帰を案内する。"""
        try:
            disabled = find_disabled_gamepad_devices()
        except Exception:
            return
        if not disabled or self._closing_event.is_set():
            return

        def _prompt():
            if self._closing_event.is_set():
                return
            dlg_parent = self._dialog_parent()
            if self.is_admin_user:
                if messagebox.askyesno(
                    self._t("startup_disabled_title"),
                    self._t("startup_disabled_admin"),
                    parent=dlg_parent,
                ):
                    self.manual_restore_physical_pad()
            else:
                messagebox.showwarning(
                    self._t("startup_disabled_title"),
                    self._t("startup_disabled_user"),
                    parent=dlg_parent,
                )

        self._post_ui(_prompt)

    def _post_ui(self, func, *args):
        """バックグラウンドスレッドから安全に UI 更新を予約する（Tkinter 直接呼び出し禁止）。"""
        if not self._closing_event.is_set():
            self._ui_queue.put((func, args))

    def _schedule_highlight(self, line_num, loop_count, is_loop, loop_limit, reset_scroll):
        """実行行ハイライトを最新1件に集約して予約する（UIキュー溢れ防止）。"""
        if self._closing_event.is_set():
            return
        with self._highlight_lock:
            prev = self._pending_highlight
            # reset_scroll が一度立ったら次の描画まで保持する
            keep_reset = reset_scroll or (prev is not None and prev[4])
            self._pending_highlight = (line_num, loop_count, is_loop, loop_limit, keep_reset)

    def _drain_ui_queue(self):
        """メインスレッド上で UI 更新キューを処理する。"""
        if self._closing_event.is_set():
            return
        try:
            for _ in range(100):
                func, args = self._ui_queue.get_nowait()
                try:
                    func(*args)
                except Exception:
                    pass
        except queue.Empty:
            pass

        with self._highlight_lock:
            hl = self._pending_highlight
            self._pending_highlight = None
        if hl is not None:
            try:
                self._highlight_line(*hl)
            except Exception:
                pass

        if not self._closing_event.is_set():
            self._drain_after_id = self.root.after(20, self._drain_ui_queue)

    def _on_window_configure(self, event):
        if not self.is_mini_mode and event.widget is self.root and self.root.state() == "normal":
            self._last_normal_geometry = self.root.geometry()

    def _load_window_state(self):
        """前回のウィンドウ位置・サイズ・各種設定を読み込んで復元する。"""
        if not os.path.exists(STATE_FILE):
            return
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            return

        lang = data.get("lang")
        if lang in LANG_CODE_TO_LABEL:
            self.lang = lang
            self.lang_combo_var.set(LANG_CODE_TO_LABEL[lang])

        if isinstance(data.get("dark_mode"), bool):
            self.dark_mode_var.set(data["dark_mode"])

        raw_fs = data.get("font_size")
        if isinstance(raw_fs, int) or (isinstance(raw_fs, str) and raw_fs.isdigit()):
            self.font_size = max(FONT_SIZE_MIN, min(FONT_SIZE_MAX, int(raw_fs)))
            self.font_size_var.set(str(self.font_size))

        if isinstance(data.get("editor_visible"), bool):
            self.editor_visible = data["editor_visible"]
        if isinstance(data.get("wide_width"), int) and data["wide_width"] >= 700:
            self._saved_wide_width = data["wide_width"]
        if isinstance(data.get("editor_extra_width"), int) and data["editor_extra_width"] >= 300:
            self._editor_extra_width = data["editor_extra_width"]
        raw_mp = data.get("mini_pos")
        if (
            isinstance(raw_mp, list)
            and len(raw_mp) == 2
            and all(isinstance(v, int) for v in raw_mp)
        ):
            self._mini_pos = (raw_mp[0], raw_mp[1])

        geom = data.get("geometry")
        is_v2 = data.get("layout_version") == LAYOUT_VERSION
        self._loaded_geom = (is_v2, geom if isinstance(geom, str) else None)
        self._loaded_zoomed = data.get("window_state") == "zoomed"

        if isinstance(data.get("port"), int) and 0 <= data["port"] <= 15:
            self.port_var.set(data["port"])
        if data.get("mode") in ("AUTO", "XInput", "DirectInput"):
            self.mode_var.set(data["mode"])
        if isinstance(data.get("keep_awake"), bool):
            self.keep_awake_var.set(data["keep_awake"])
        if isinstance(data.get("loop_count"), str) and data["loop_count"].isdigit():
            self.loop_count_var.set(data["loop_count"])
        if isinstance(data.get("loop"), bool):
            self.loop_var.set(data["loop"])
            self._on_toggle_loop()
        if isinstance(data.get("countdown"), str):
            try:
                if float(data["countdown"]) >= 0:
                    self.countdown_var.set(data["countdown"])
            except ValueError:
                pass
        if isinstance(data.get("jitter_ms"), str) and data["jitter_ms"].isdigit():
            self.jitter_ms_var.set(data["jitter_ms"])
        if isinstance(data.get("jitter"), bool):
            self.jitter_var.set(data["jitter"])
            self._on_toggle_jitter()
        if isinstance(data.get("wait_first"), bool):
            self.wait_first_var.set(data["wait_first"])
        if isinstance(data.get("record_sticks"), bool):
            self.record_sticks_var.set(data["record_sticks"])
        if isinstance(data.get("passthrough"), bool):
            self.passthrough_var.set(data["passthrough"])
        if isinstance(data.get("auto_swap"), bool):
            self.auto_swap_var.set(data["auto_swap"])
            if self.auto_swap_var.get() and self.passthrough_var.get():
                self.auto_swap_var.set(False)
        if isinstance(data.get("auto_scroll"), bool):
            self.auto_scroll_var.set(data["auto_scroll"])
        if isinstance(data.get("hotkey_enabled"), bool):
            self.hotkey_var.set(data["hotkey_enabled"])
        if data.get("hk_play") in HOTKEY_VKS:
            self.hk_play_var.set(data["hk_play"])
        if data.get("hk_rec") in HOTKEY_VKS:
            self.hk_rec_var.set(data["hk_rec"])
        if data.get("hk_pause") in HOTKEY_VKS:
            self.hk_pause_var.set(data["hk_pause"])

        saved_file = data.get("current_file")
        if isinstance(saved_file, str) and saved_file:
            saved_dir = os.path.dirname(saved_file) or "."
            if os.path.isfile(saved_file) or os.path.isdir(saved_dir):
                self.current_file = saved_file
                self.file_label.config(text=self._t("current_file", path=self.current_file))
            if os.path.isfile(saved_file):
                try:
                    with open(saved_file, "r", encoding="utf-8") as f:
                        content = f.read()
                    self.text_area.delete("1.0", tk.END)
                    self.text_area.insert("1.0", content)
                    self._saved_content = self.text_area.get("1.0", "end-1c")
                except OSError:
                    pass

    def _save_window_state(self):
        """現在のウィンドウ位置・サイズ・各種設定を JSON に保存する。"""
        try:
            if self.is_mini_mode and self.mini_win is not None and self.mini_win.winfo_exists():
                self._mini_pos = (self.mini_win.winfo_x(), self.mini_win.winfo_y())
                win_state = "zoomed" if self._was_zoomed_before_mini else "normal"
            else:
                win_state = self.root.state()
                if win_state == "normal":
                    self._last_normal_geometry = self.root.geometry()
                    if self.editor_visible:
                        left_w, _ = self._measure_left_pane()
                        cur_w = self.root.winfo_width()
                        if cur_w >= left_w + 100:
                            self._saved_wide_width = cur_w
                            self._editor_extra_width = max(self._min_editor_width(), cur_w - left_w)
            data = {
                "layout_version": LAYOUT_VERSION,
                "lang": self.lang,
                "dark_mode": bool(self.dark_mode_var.get()),
                "font_size": int(self.font_size),
                "editor_visible": bool(self.editor_visible),
                "wide_width": int(self._saved_wide_width),
                "editor_extra_width": int(self._editor_extra_width),
                "mini_pos": list(self._mini_pos) if self._mini_pos is not None else None,
                "geometry": self._last_normal_geometry,
                "window_state": "zoomed" if win_state == "zoomed" else "normal",
                "port": int(self.port_var.get()),
                "mode": self.mode_var.get(),
                "keep_awake": bool(self.keep_awake_var.get()),
                "loop": bool(self.loop_var.get()),
                "loop_count": self.loop_count_var.get().strip(),
                "countdown": self.countdown_var.get().strip(),
                "jitter": bool(self.jitter_var.get()),
                "jitter_ms": self.jitter_ms_var.get().strip(),
                "wait_first": bool(self.wait_first_var.get()),
                "record_sticks": bool(self.record_sticks_var.get()),
                "passthrough": bool(self.passthrough_var.get()),
                "auto_swap": bool(self.auto_swap_var.get()),
                "auto_scroll": bool(self.auto_scroll_var.get()),
                "hotkey_enabled": bool(self.hotkey_var.get()),
                "hk_play": self.hk_play_var.get(),
                "hk_rec": self.hk_rec_var.get(),
                "hk_pause": self.hk_pause_var.get(),
                "current_file": self.current_file,
            }
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def _init_vgamepad(self):
        if not HAS_VGAMEPAD:
            self.vgamepad_error = self._t("err_no_vgamepad")
            return
        # 自動入替がOFFのときだけ常時接続にする（ONのときは再生時だけ仮想パッドを接続）
        if not self.auto_swap_var.get():
            self._connect_virtual_gamepad()

    def _probe_virtual_xinput_slot(self):
        """
        Windows 11 (GameInput) では vigem_target_x360_get_user_index が物理Xbox Oneパッドと別枠で 0 を返すため、
        デッドゾーン未満の微小値 (13 -> 29 / 32767 = 0.08%) を一瞬送って実 XInput スロット番号を確実に特定する。
        """
        with self._vgamepad_lock:
            pad = self.gamepad_out
            if pad is None:
                self._virtual_xinput_slot = None
                return None
            orig_rx = pad.report.sThumbRX
            try:
                pad.report.sThumbRX = 13
                pad.update()
                time.sleep(0.012)
                cand1 = {
                    s for s in range(4)
                    if (r := get_xinput_raw_gamepad(s)) is not None and r[5] == 13
                }
                pad.report.sThumbRX = 29
                pad.update()
                time.sleep(0.012)
                cand2 = {
                    s for s in range(4)
                    if (r := get_xinput_raw_gamepad(s)) is not None and r[5] == 29
                }
                hits = sorted(cand1 & cand2)
                self._virtual_xinput_slot = hits[0] if hits else None
            except Exception:
                pass
            finally:
                try:
                    pad.report.sThumbRX = orig_rx
                    pad.update()
                except Exception:
                    pass
            return self._virtual_xinput_slot

    def _get_virtual_xinput_slot(self):
        """現在接続中の仮想コントローラーが占有している実 XInput スロット番号 (0〜3) を返す。未接続時は None。"""
        if self.gamepad_out is None:
            return None
        mask = 0
        for s in range(4):
            if get_xinput_raw_gamepad(s) is not None:
                mask |= 1 << s
        if self._virtual_xinput_slot is None or mask != self._last_active_xinput_mask:
            if not (self.is_playing and not self.is_paused):
                self._probe_virtual_xinput_slot()
                self._last_active_xinput_mask = mask
        return self._virtual_xinput_slot

    def _connect_virtual_gamepad(self):
        if not HAS_VGAMEPAD:
            self.vgamepad_error = self._t("err_no_vgamepad")
            return False
        with self._vgamepad_lock:
            if self.gamepad_out is not None:
                return True
            before = {s for s in range(4) if get_xinput_raw_gamepad(s) is not None}
            try:
                self.gamepad_out = vg.VX360Gamepad()
                self.vgamepad_error = None
            except Exception as e:
                self.vgamepad_error = self._t("err_vgamepad_init", err=e)
                return False

            # 新規出現スロットを待ち、確実に実スロット番号を特定する
            deadline = time.perf_counter() + 0.35
            detected = None
            while time.perf_counter() < deadline:
                after = {s for s in range(4) if get_xinput_raw_gamepad(s) is not None}
                diff = sorted(after - before)
                if diff:
                    detected = diff[0]
                    break
                time.sleep(0.02)
            if detected is not None:
                self._virtual_xinput_slot = detected
                mask = 0
                for s in range(4):
                    if get_xinput_raw_gamepad(s) is not None:
                        mask |= 1 << s
                self._last_active_xinput_mask = mask
            else:
                self._probe_virtual_xinput_slot()
            return True

    def _disconnect_virtual_gamepad(self):
        with self._vgamepad_lock:
            pad = self.gamepad_out
            self._virtual_xinput_slot = None
            self._last_active_xinput_mask = -1
            if pad is not None:
                try:
                    self._release_all_virtual_buttons()
                except Exception:
                    pass
                # 参照が残って __del__ が遅延しても確実に即切断するため、明示的にバスから取り外す
                if _vcli is not None:
                    try:
                        busp = getattr(pad, "_busp", None)
                        devp = getattr(pad, "_devicep", None)
                        if busp and devp:
                            _vcli.vigem_target_remove(busp, devp)
                    except Exception:
                        pass
                # バックグラウンドスレッドからの gc.collect() は Tkinter/Tcl オブジェクトを
                # 別スレッドで破棄してヒープ破損 (0xC0000374) を起こすため呼ばない。
                self.gamepad_out = None
                del pad

    def _build_ui(self):
        pad = {"padx": 10, "pady": 4}

        # 左右2カラムのメイン領域（左: 操作パネル / 右: 記録内容プレビュー・直接編集）
        self.main_body = ttk.Frame(self.root)
        self.main_body.pack(fill="both", expand=True)

        self.left_pane = ttk.Frame(self.main_body)
        self.left_pane.pack(side="left", fill="y", expand=False)

        # ヘッダーバー（言語・文字サイズ・ダークモード・右側編集欄の表示切替）
        header_bar = ttk.Frame(self.left_pane)
        header_bar.pack(fill="x", padx=10, pady=(6, 2))

        self.lbl_lang = ttk.Label(header_bar, text="言語:")
        self.lbl_lang.pack(side="left")
        self.lang_combo_var = tk.StringVar(value=LANG_CODE_TO_LABEL[self.lang])
        self.lang_combo = ttk.Combobox(
            header_bar,
            textvariable=self.lang_combo_var,
            values=[label for _, label in LANGUAGES],
            width=10,
            state="readonly",
        )
        self.lang_combo.pack(side="left", padx=(4, 10))
        self.lang_combo.bind("<<ComboboxSelected>>", self._on_language_selected)

        self.lbl_font_size = ttk.Label(header_bar, text="文字サイズ:")
        self.lbl_font_size.pack(side="left")
        self.btn_font_minus = ttk.Button(
            header_bar,
            text="-",
            width=2,
            command=lambda: self.adjust_font_size(-1),
        )
        self.btn_font_minus.pack(side="left", padx=(3, 1))
        self.font_size_var = tk.StringVar(value=str(self.font_size))
        self.font_size_spin = ttk.Spinbox(
            header_bar,
            from_=FONT_SIZE_MIN,
            to=FONT_SIZE_MAX,
            textvariable=self.font_size_var,
            width=3,
            command=self._on_font_spin_changed,
        )
        self.font_size_spin.pack(side="left", padx=(0, 1))
        self.font_size_spin.bind("<Return>", self._on_font_spin_changed)
        self.font_size_spin.bind("<FocusOut>", self._on_font_spin_changed)
        self.btn_font_plus = ttk.Button(
            header_bar,
            text="+",
            width=2,
            command=lambda: self.adjust_font_size(1),
        )
        self.btn_font_plus.pack(side="left", padx=(0, 8))

        self.btn_toggle_editor = ttk.Button(
            header_bar,
            text="編集欄を隠す ◀",
            command=self.toggle_editor_pane,
        )
        self.btn_toggle_editor.pack(side="right", padx=(6, 0))

        self.btn_mini_mode = ttk.Button(
            header_bar,
            text="📌 ミニモード",
            command=self.enter_mini_mode,
        )
        self.btn_mini_mode.pack(side="right", padx=(6, 0))

        self.chk_dark = ttk.Checkbutton(
            header_bar,
            text="🌙 ダークモード",
            variable=self.dark_mode_var,
            command=self._apply_theme,
        )
        self.chk_dark.pack(side="right")

        # ステータスバー（上部）
        self.status_frame = ttk.LabelFrame(self.left_pane, text="コントローラー状態", padding=6)
        self.status_frame.pack(fill="x", **pad)

        top_row = ttk.Frame(self.status_frame)
        top_row.pack(fill="x")

        self.lbl_port = ttk.Label(top_row, text="入力ポート:")
        self.lbl_port.pack(side="left")
        self.port_var = tk.IntVar(value=0)
        self.port_var.trace_add("write", lambda *_: self._sync_passthrough_config())
        self.port_combo = ttk.Combobox(
            top_row, textvariable=self.port_var, values=list(range(16)), width=4, state="readonly"
        )
        self.port_combo.pack(side="left", padx=(4, 10))

        self.lbl_mode = ttk.Label(top_row, text="方式:")
        self.lbl_mode.pack(side="left")
        self.mode_var = tk.StringVar(value="AUTO")
        self.mode_var.trace_add("write", lambda *_: self._sync_passthrough_config())
        self.mode_combo = ttk.Combobox(
            top_row,
            textvariable=self.mode_var,
            values=["AUTO", "XInput", "DirectInput"],
            width=11,
            state="readonly",
        )
        self.mode_combo.pack(side="left", padx=(4, 12))

        self.conn_label = ttk.Label(top_row, text="確認中...", font=("Meiryo", 9, "bold"))
        self.conn_label.pack(side="left")

        self.state_label = ttk.Label(top_row, text="待機中", style="Muted.TLabel")
        self.state_label.pack(side="right")

        keep_row = ttk.Frame(self.status_frame)
        keep_row.pack(fill="x", pady=(4, 0))

        self.keep_awake_var = tk.BooleanVar(value=True)
        self.chk_keep_awake = ttk.Checkbutton(
            keep_row,
            text="起動中は物理パッドの自動電源オフを防止（3分ごとに微小信号を送信）",
            variable=self.keep_awake_var,
            command=self._on_toggle_keep_awake,
        )
        self.chk_keep_awake.pack(side="left")

        # 操作ボタンエリア
        self.ctrl_frame = ttk.LabelFrame(self.left_pane, text="記録・再生コントロール", padding=6)
        self.ctrl_frame.pack(fill="x", **pad)

        btn_row1 = ttk.Frame(self.ctrl_frame)
        btn_row1.pack(fill="x", pady=(0, 6))

        self.btn_record = tk.Button(
            btn_row1,
            text="● 記録開始 (Record)",
            bg="#d9534f",
            fg="white",
            font=("Meiryo", 9, "bold"),
            width=16,
            command=self.start_recording,
        )
        self.btn_record.pack(side="left", padx=(0, 6))

        self.btn_play = tk.Button(
            btn_row1,
            text="▶ 再生 (Play)",
            bg="#28a745",
            fg="white",
            font=("Meiryo", 9, "bold"),
            width=14,
            command=self.start_playing,
        )
        self.btn_play.pack(side="left", padx=(0, 6))

        self.btn_pause = tk.Button(
            btn_row1,
            text="⏸ 一時停止",
            bg="#d97706",
            fg="white",
            font=("Meiryo", 9, "bold"),
            width=12,
            state="disabled",
            command=self.toggle_pause,
        )
        self.btn_pause.pack(side="left", padx=(0, 6))

        self.btn_stop = tk.Button(
            btn_row1,
            text="■ 停止 (Stop)",
            bg="#5a6268",
            fg="white",
            font=("Meiryo", 9, "bold"),
            width=12,
            state="disabled",
            command=self.stop_all,
        )
        self.btn_stop.pack(side="left", padx=(0, 6))

        # 再生オプション行（ループ・開始待機）
        btn_row1b = ttk.Frame(self.ctrl_frame)
        btn_row1b.pack(fill="x", pady=(0, 6))

        self.loop_var = tk.BooleanVar(value=False)
        self.chk_loop = ttk.Checkbutton(
            btn_row1b,
            text="ループ再生",
            variable=self.loop_var,
            command=self._on_toggle_loop,
        )
        self.chk_loop.pack(side="left", padx=(0, 6))

        self.lbl_loop_count = ttk.Label(btn_row1b, text="回数(0=無限):")
        self.lbl_loop_count.pack(side="left")
        self.loop_count_var = tk.StringVar(value="0")
        self.loop_count_var.trace_add("write", self._on_loop_count_var_written)
        self.loop_count_spin = ttk.Spinbox(
            btn_row1b,
            from_=0,
            to=99999,
            textvariable=self.loop_count_var,
            width=5,
            state="disabled",
        )
        self.loop_count_spin.pack(side="left", padx=(3, 3))
        self.loop_count_spin.bind("<FocusOut>", self._on_loop_spin_focus_out)
        self.loop_count_spin.bind("<Return>", self._on_loop_spin_focus_out)

        self.btn_loop_minus = ttk.Button(
            btn_row1b,
            text="-10",
            width=4,
            state="disabled",
            command=lambda: self.adjust_loop_count(-10),
        )
        self.btn_loop_minus.pack(side="left", padx=(0, 2))

        self.btn_loop_plus = ttk.Button(
            btn_row1b,
            text="+10",
            width=4,
            state="disabled",
            command=lambda: self.adjust_loop_count(10),
        )
        self.btn_loop_plus.pack(side="left", padx=(0, 14))

        self.lbl_countdown = ttk.Label(btn_row1b, text="開始待機(秒):")
        self.lbl_countdown.pack(side="left")
        self.countdown_var = tk.StringVar(value="0")
        self.countdown_spin = ttk.Spinbox(
            btn_row1b,
            from_=0,
            to=30,
            textvariable=self.countdown_var,
            width=4,
        )
        self.countdown_spin.pack(side="left", padx=(3, 0))

        # オプション行2: 記録設定
        btn_row2 = ttk.Frame(self.ctrl_frame)
        btn_row2.pack(fill="x")

        self.wait_first_var = tk.BooleanVar(value=True)
        self.chk_wait_first = ttk.Checkbutton(
            btn_row2,
            text="最初のボタンが押された瞬間から記録する（冒頭の無操作時間をカット）",
            variable=self.wait_first_var,
        )
        self.chk_wait_first.pack(side="left")

        btn_row2_sticks = ttk.Frame(self.ctrl_frame)
        btn_row2_sticks.pack(fill="x", pady=(4, 0))

        self.record_sticks_var = tk.BooleanVar(value=False)
        self.chk_record_sticks = ttk.Checkbutton(
            btn_row2_sticks,
            text="アナログスティックも記録する (LSTICK / RSTICK)",
            variable=self.record_sticks_var,
        )
        self.chk_record_sticks.pack(side="left")

        # オプション行2b: 仮想パッド常時中継（FF14等で1P入替不要）
        btn_row2b = ttk.Frame(self.ctrl_frame)
        btn_row2b.pack(fill="x", pady=(4, 0))

        self.passthrough_var = tk.BooleanVar(value=False)
        self.chk_passthrough = ttk.Checkbutton(
            btn_row2b,
            text="⚡ 待機中は物理パッド入力を仮想パッドへ中継（FF14等で推奨・切替0秒・デバイス無効化なし）",
            variable=self.passthrough_var,
            command=self._on_toggle_passthrough,
        )
        self.chk_passthrough.pack(side="left")

        # オプション行3: 1P自動入替
        btn_row3 = ttk.Frame(self.ctrl_frame)
        btn_row3.pack(fill="x", pady=(4, 0))

        self.auto_swap_var = tk.BooleanVar(value=False)
        self.chk_auto_swap = ttk.Checkbutton(
            btn_row3,
            text="再生時だけ物理パッドと1Pを自動入替（停止で元に戻す・要管理者権限）",
            variable=self.auto_swap_var,
            command=self._on_toggle_auto_swap,
        )
        self.chk_auto_swap.pack(side="left")

        self.btn_restore_pad = ttk.Button(
            btn_row3,
            text="🔄 物理パッドを戻す",
            command=self.manual_restore_physical_pad,
        )
        self.btn_restore_pad.pack(side="right")

        # オプション行4: ランダム揺らぎ + グローバルホットキー
        btn_row4 = ttk.Frame(self.ctrl_frame)
        btn_row4.pack(fill="x", pady=(4, 0))

        self.jitter_var = tk.BooleanVar(value=False)
        self.chk_jitter = ttk.Checkbutton(
            btn_row4,
            text="ループ時にタイミングを少しずらす（ランダム揺らぎ）",
            variable=self.jitter_var,
            command=self._on_toggle_jitter,
        )
        self.chk_jitter.pack(side="left")

        self.lbl_jitter_ms = ttk.Label(btn_row4, text="追加幅(+ms):")
        self.lbl_jitter_ms.pack(side="left", padx=(8, 0))
        self.jitter_ms_var = tk.StringVar(value="30")
        self.jitter_ms_spin = ttk.Spinbox(
            btn_row4,
            from_=0,
            to=5000,
            increment=10,
            textvariable=self.jitter_ms_var,
            width=6,
            state="disabled",
        )
        self.jitter_ms_spin.pack(side="left", padx=(4, 0))

        btn_row5 = ttk.Frame(self.ctrl_frame)
        btn_row5.pack(fill="x", pady=(4, 0))

        self.hotkey_var = tk.BooleanVar(value=True)
        self.chk_hotkey = ttk.Checkbutton(
            btn_row5,
            text="グローバルホットキー",
            variable=self.hotkey_var,
            command=self._sync_hotkey_config,
        )
        self.chk_hotkey.pack(side="left")

        self.lbl_hk_play = ttk.Label(btn_row5, text="再生/停止:")
        self.lbl_hk_play.pack(side="left", padx=(10, 0))
        self.hk_play_var = tk.StringVar(value="F9")
        self.hk_play_combo = ttk.Combobox(
            btn_row5,
            textvariable=self.hk_play_var,
            values=HOTKEY_NAMES,
            width=9,
            state="readonly",
        )
        self.hk_play_combo.pack(side="left", padx=(4, 8))
        self.hk_play_combo.bind("<<ComboboxSelected>>", self._sync_hotkey_config)

        self.lbl_hk_rec = ttk.Label(btn_row5, text="記録/停止:")
        self.lbl_hk_rec.pack(side="left")
        self.hk_rec_var = tk.StringVar(value="F10")
        self.hk_rec_combo = ttk.Combobox(
            btn_row5,
            textvariable=self.hk_rec_var,
            values=HOTKEY_NAMES,
            width=9,
            state="readonly",
        )
        self.hk_rec_combo.pack(side="left", padx=(4, 8))
        self.hk_rec_combo.bind("<<ComboboxSelected>>", self._sync_hotkey_config)

        self.lbl_hk_pause = ttk.Label(btn_row5, text="一時停止/再開:")
        self.lbl_hk_pause.pack(side="left")
        self.hk_pause_var = tk.StringVar(value="F11")
        self.hk_pause_combo = ttk.Combobox(
            btn_row5,
            textvariable=self.hk_pause_var,
            values=HOTKEY_NAMES,
            width=9,
            state="readonly",
        )
        self.hk_pause_combo.pack(side="left", padx=(4, 0))
        self.hk_pause_combo.bind("<<ComboboxSelected>>", self._sync_hotkey_config)

        # ファイル操作エリア（左カラム下部）
        self.file_frame = ttk.LabelFrame(self.left_pane, text="マクロファイル操作（メモ帳などで編集可能）", padding=6)
        self.file_frame.pack(fill="x", padx=10, pady=(4, 10))

        file_row = ttk.Frame(self.file_frame)
        file_row.pack(fill="x")

        self.btn_open = ttk.Button(file_row, text="📂 ファイルを開く", command=self.load_file)
        self.btn_open.pack(side="left", padx=(0, 6))
        self.btn_save = ttk.Button(file_row, text="💾 保存する", command=self.save_file)
        self.btn_save.pack(side="left", padx=(0, 6))
        self.btn_save_as = ttk.Button(file_row, text="💾 名前を付けて保存", command=self.save_file_as)
        self.btn_save_as.pack(side="left", padx=(0, 6))
        self.btn_notepad = ttk.Button(file_row, text="📝 メモ帳で開く", command=self.open_in_notepad)
        self.btn_notepad.pack(side="left", padx=(12, 0))

        self.file_label = ttk.Label(self.file_frame, text=f"現在のファイル: {self.current_file}", style="Muted.TLabel")
        self.file_label.pack(anchor="w", pady=(4, 0))

        # テキストエディタエリア（右カラム）
        self.editor_frame = ttk.LabelFrame(self.main_body, text="記録内容プレビュー / 直接編集", padding=6)
        self.editor_frame.pack(side="left", fill="both", expand=True, padx=(0, 10), pady=(6, 10))

        editor_top = ttk.Frame(self.editor_frame)
        editor_top.pack(fill="x", pady=(0, 2))

        self.auto_scroll_var = tk.BooleanVar(value=True)
        self.chk_auto_scroll = ttk.Checkbutton(
            editor_top,
            text="再生・記録中の自動スクロール",
            variable=self.auto_scroll_var,
        )
        self.chk_auto_scroll.pack(side="left")

        self.btn_wait_plus = ttk.Button(
            editor_top,
            text="+0.001",
            width=8,
            command=lambda: self.adjust_all_waits(0.001),
        )
        self.btn_wait_plus.pack(side="right", padx=(4, 0))

        self.btn_wait_minus = ttk.Button(
            editor_top,
            text="-0.001",
            width=8,
            command=lambda: self.adjust_all_waits(-0.001),
        )
        self.btn_wait_minus.pack(side="right", padx=(4, 0))

        self.lbl_bulk_wait = ttk.Label(editor_top, text="全WAIT一括調整:")
        self.lbl_bulk_wait.pack(side="right")

        editor_top2 = ttk.Frame(self.editor_frame)
        editor_top2.pack(fill="x", pady=(0, 4))

        self.duration_label = ttk.Label(editor_top2, text="", style="Muted.TLabel")
        self.duration_label.pack(side="left")

        text_container = ttk.Frame(self.editor_frame)
        text_container.pack(fill="both", expand=True)

        text_scroll = ttk.Scrollbar(text_container)
        text_scroll.pack(side="right", fill="y")

        self.text_area = tk.Text(
            text_container,
            font=("Consolas", 10),
            width=36,
            undo=True,
            yscrollcommand=text_scroll.set,
        )
        self.text_area.pack(fill="both", expand=True)
        text_scroll.config(command=self.text_area.yview)

        # 実行中の行を強調表示するタグ
        self.text_area.tag_configure(
            "current_line",
            background="#ffe066",
            foreground="#000000",
            font=("Consolas", 10, "bold"),
        )

        self.text_area.insert("1.0", MACRO_HEADER + "\n")
        self._saved_content = self.text_area.get("1.0", "end-1c")
        self.text_area.bind("<KeyRelease>", self._on_editor_changed)

        self._action_tk_buttons = [
            self.btn_record,
            self.btn_play,
            self.btn_pause,
            self.btn_stop,
        ]
        self._all_comboboxes = [
            self.lang_combo,
            self.port_combo,
            self.mode_combo,
            self.hk_play_combo,
            self.hk_rec_combo,
            self.hk_pause_combo,
        ]
        self._all_spinboxes = [
            self.font_size_spin,
            self.loop_count_spin,
            self.countdown_spin,
            self.jitter_ms_spin,
        ]

    def _on_editor_changed(self, _event=None):
        self._update_duration_label()
        self._update_window_title()

    def _update_duration_label(self):
        """エディタ内の WAIT 合計から1周および全体の所要時間を計算して表示する。"""
        if not hasattr(self, "text_area") or not hasattr(self, "duration_label"):
            return
        raw_text = self.text_area.get("1.0", "end-1c")
        total_wait = 0.0
        pattern = re.compile(r"^\s*WAIT\s+(\S+)", re.IGNORECASE)
        for line in raw_text.splitlines():
            clean = line.split("#", 1)[0]
            m = pattern.match(clean)
            if m:
                try:
                    _val = float(m.group(1))
                    if math.isfinite(_val) and _val >= 0:
                        total_wait += _val
                except ValueError:
                    pass

        sec_str = format_duration(total_wait)
        if self.loop_var.get():
            raw_cnt = self.loop_count_var.get().strip()
            try:
                cnt = int(raw_cnt)
            except ValueError:
                cnt = 0
            if cnt > 0:
                text = self._t("duration_loop", sec=sec_str, count=cnt, total=format_duration(total_wait * cnt))
            else:
                text = self._t("duration_inf", sec=sec_str)
        else:
            text = self._t("duration_single", sec=sec_str)
        self.duration_label.config(text=text)
        self._update_mini_loop_label()

    def _confirm_save_if_dirty(self):
        """未保存の変更がある場合に確認ダイアログを出す。続行可能なら True、キャンセルなら False。"""
        if not self._is_dirty():
            return True
        ans = messagebox.askyesnocancel(
            self._t("unsaved_title"),
            self._t("unsaved_msg"),
            parent=self._dialog_parent(),
        )
        if ans is None:
            return False
        if ans is True:
            return self.save_file()
        return True

    def _poll_controller_status(self):
        if self._closing_event.is_set():
            return
        if not self._device_swap_event.is_set():
            try:
                idx = self.port_var.get()
                mode = self.mode_var.get()
                vslot = self._get_virtual_xinput_slot()
                pressed, detected = get_controller_state(idx, mode, exclude_xinput_slot=vslot)
                if pressed is None:
                    self.conn_label.config(text=self._t("disconnected", idx=idx), foreground="#d9534f")
                else:
                    btns = ", ".join(sorted(pressed)) if pressed else self._t("none_input")
                    self.conn_label.config(
                        text=self._t("connected", idx=idx, detected=detected, btns=btns),
                        foreground="#28a745",
                    )
            except Exception:
                pass
        if not self._closing_event.is_set():
            self._poll_after_id = self.root.after(150, self._poll_controller_status)

    def _update_buttons_state(self, running):
        if running:
            self.btn_record.config(state="disabled")
            self.btn_play.config(state="disabled")
            self.btn_pause.config(state="normal", text=self._t("btn_pause"), bg="#d97706")
            self.btn_stop.config(state="normal")
            self.chk_loop.config(state="disabled" if self.is_recording else "normal")
            self._on_toggle_loop(from_ui=False)
            self.countdown_spin.config(state="disabled")
            self.chk_jitter.config(state="disabled")
            self.jitter_ms_spin.config(state="disabled")
            self.chk_wait_first.config(state="disabled")
            self.chk_record_sticks.config(state="disabled")
            self.chk_passthrough.config(state="disabled")
            self.chk_auto_swap.config(state="disabled")
            self.btn_restore_pad.config(state="disabled")
            self.btn_open.config(state="disabled")
            self.btn_wait_minus.config(state="disabled")
            self.btn_wait_plus.config(state="disabled")
            self.hk_play_combo.config(state="disabled")
            self.hk_rec_combo.config(state="disabled")
            self.hk_pause_combo.config(state="disabled")
        else:
            self.btn_record.config(state="normal")
            self.btn_play.config(state="normal")
            self.btn_pause.config(state="disabled", text=self._t("btn_pause"), bg="#d97706")
            self.btn_stop.config(state="disabled")
            self.chk_loop.config(state="normal")
            self.countdown_spin.config(state="normal")
            self.chk_jitter.config(state="normal")
            self.chk_wait_first.config(state="normal")
            self.chk_record_sticks.config(state="normal")
            self.chk_passthrough.config(state="normal")
            self.chk_auto_swap.config(state="normal")
            self.btn_restore_pad.config(state="normal")
            self.btn_open.config(state="normal")
            self._on_toggle_loop(from_ui=False)
            self._on_toggle_jitter()
            self._sync_hotkey_config()
            self.btn_wait_minus.config(state="normal")
            self.btn_wait_plus.config(state="normal")
        self._sync_mini_buttons()
        self._update_mini_loop_label()

    def _refresh_pause_status_label(self):
        """一時停止中のステータスラベルを現在の状態に合わせて更新する。"""
        if self.is_recording:
            self.state_label.config(text=self._t("paused_rec_status"), foreground="#e0a800")
        elif self.is_playing:
            if self._play_progress is not None:
                line_num, loop_count, is_loop, loop_limit = self._play_progress
                if is_loop:
                    if loop_limit > 0:
                        txt = self._t("paused_loop_lim", loop=loop_count, limit=loop_limit, line=line_num)
                    else:
                        txt = self._t("paused_loop_inf", loop=loop_count, line=line_num)
                else:
                    txt = self._t("paused_line", line=line_num)
                self.state_label.config(text=txt, foreground="#e0a800")
            else:
                self.state_label.config(text=self._t("paused_status"), foreground="#e0a800")

    def _restore_playing_status_label(self):
        """再生再開時のステータスラベルを現在の進捗に合わせて更新する。"""
        if not self.is_playing or self.is_paused:
            return
        if self._play_progress is not None:
            line_num, loop_count, is_loop, loop_limit = self._play_progress
            if is_loop:
                if loop_limit > 0:
                    txt = self._t("playing_loop_lim", loop=loop_count, limit=loop_limit, line=line_num)
                else:
                    txt = self._t("playing_loop_inf", loop=loop_count, line=line_num)
            else:
                txt = self._t("playing_line", line=line_num)
            self.state_label.config(text=txt, foreground="#28a745")
        else:
            self.state_label.config(text=self._t("playing_status"), foreground="#28a745")

    def toggle_pause(self):
        """再生中または記録中の一時停止／再開を切り替える。"""
        if not (self.is_playing or self.is_recording):
            return
        self.is_paused = not self.is_paused
        if self.is_paused:
            self.pause_event.set()
            self.btn_pause.config(text=self._t("btn_resume"), bg="#17a2b8")
            self._refresh_pause_status_label()
        else:
            self.btn_pause.config(text=self._t("btn_pause"), bg="#d97706")
            if self.is_recording:
                self.state_label.config(text=self._t("recording_status"), foreground="#d9534f")
            elif self.is_playing:
                self._restore_playing_status_label()
            self.pause_event.clear()
        self._sync_mini_buttons()

    def adjust_all_waits(self, delta):
        """エディタ内のすべての WAIT 行の秒数を delta 秒だけ一括で増減する。"""
        if self.is_recording or self.is_playing:
            return
        raw_text = self.text_area.get("1.0", "end-1c")
        lines = raw_text.splitlines()
        changed = False
        new_lines = []
        pattern = re.compile(r"^(\s*WAIT\s+)([^\s#]+)(.*)$", re.IGNORECASE)

        for line in lines:
            m = pattern.match(line)
            if m:
                prefix, num_str, suffix = m.groups()
                try:
                    val = float(num_str)
                    if not math.isfinite(val):
                        raise ValueError
                    new_val = max(0.0, round(val + delta, 3))
                    new_lines.append(f"{prefix}{new_val:.3f}{suffix}")
                    changed = True
                    continue
                except ValueError:
                    pass
            new_lines.append(line)

        if not changed:
            return

        yview = self.text_area.yview()
        self.text_area.edit_separator()
        self.text_area.delete("1.0", tk.END)
        self.text_area.insert("1.0", "\n".join(new_lines) + "\n")
        self.text_area.edit_separator()
        self.text_area.yview_moveto(yview[0])
        self._update_duration_label()
        self._update_window_title()

    def start_recording(self):
        if self.is_recording or self.is_playing or self._is_restoring or self.is_mini_mode:
            return
        if not self._confirm_save_if_dirty():
            return
        idx = self.port_var.get()
        mode = self.mode_var.get()
        vslot = self._get_virtual_xinput_slot()
        pressed, _ = get_controller_state(idx, mode, exclude_xinput_slot=vslot)
        if pressed is None:
            messagebox.showwarning(
                self._t("warn_disconnected_title"),
                self._t("warn_disconnected_msg", idx=idx, mode=mode),
                parent=self._dialog_parent(),
            )
            return

        self.is_recording = True
        self.is_paused = False
        self.stop_event.clear()
        self.pause_event.clear()
        self._update_buttons_state(True)
        self.state_label.config(text=self._t("recording_status"), foreground="#d9534f")

        self.text_area.delete("1.0", tk.END)
        self.text_area.insert(tk.END, MACRO_HEADER + "\n")
        self._update_duration_label()
        self._update_window_title()

        wait_first = bool(self.wait_first_var.get())
        record_sticks = bool(self.record_sticks_var.get())
        t = threading.Thread(
            target=self._record_worker,
            args=(idx, mode, wait_first, record_sticks),
            daemon=True,
        )
        self._active_worker = t
        t.start()

    def _record_worker(self, idx, mode, wait_first=True, record_sticks=False):
        try:
            self._record_worker_body(idx, mode, wait_first, record_sticks)
        finally:
            self._post_ui(self._on_worker_finished)

    def _record_worker_body(self, idx, mode, wait_first=True, record_sticks=False):
        vslot = self._get_virtual_xinput_slot()
        prev_pressed, prev_ls, prev_rs, _ = get_controller_state_full(idx, mode, exclude_xinput_slot=vslot)
        if prev_pressed is None:
            prev_pressed = set()
            prev_ls = (0.0, 0.0)
            prev_rs = (0.0, 0.0)
        last_event_time = None
        started = not wait_first
        if started:
            last_event_time = time.perf_counter()

        def _stick_changed(prev_s, curr_s):
            if prev_s == curr_s:
                return False
            if curr_s == (0.0, 0.0) and prev_s != (0.0, 0.0):
                return True
            return (
                abs(curr_s[0] - prev_s[0]) >= STICK_CHANGE_THRESHOLD
                or abs(curr_s[1] - prev_s[1]) >= STICK_CHANGE_THRESHOLD
            )

        while not self.stop_event.is_set():
            if self.pause_event.is_set():
                paused_elapsed = 0.0
                if started:
                    now = time.perf_counter()
                    need_release = bool(prev_pressed) or (
                        record_sticks and (prev_ls != (0.0, 0.0) or prev_rs != (0.0, 0.0))
                    )
                    if need_release:
                        elapsed = now - last_event_time
                        if elapsed >= 0.001:
                            self._post_ui(self._append_text, f"WAIT {elapsed:.3f}\n")
                        for btn in sorted(prev_pressed):
                            self._post_ui(self._append_text, f"RELEASE {btn}\n")
                        if record_sticks and prev_ls != (0.0, 0.0):
                            self._post_ui(self._append_text, "LSTICK 0.00 0.00\n")
                        if record_sticks and prev_rs != (0.0, 0.0):
                            self._post_ui(self._append_text, "RSTICK 0.00 0.00\n")
                        prev_pressed = set()
                        prev_ls = (0.0, 0.0)
                        prev_rs = (0.0, 0.0)
                        paused_elapsed = 0.0
                    else:
                        paused_elapsed = now - last_event_time
                while self.pause_event.is_set() and not self.stop_event.is_set():
                    self.stop_event.wait(0.02)
                if self.stop_event.is_set():
                    break
                resumed_pressed, resumed_ls, resumed_rs, _ = get_controller_state_full(
                    idx, mode, exclude_xinput_slot=self._get_virtual_xinput_slot()
                )
                if resumed_pressed is not None:
                    prev_pressed = resumed_pressed
                    prev_ls = resumed_ls
                    prev_rs = resumed_rs
                if started:
                    last_event_time = time.perf_counter() - paused_elapsed
                continue

            curr_pressed, curr_ls, curr_rs, _ = get_controller_state_full(
                idx, mode, exclude_xinput_slot=self._get_virtual_xinput_slot()
            )
            if curr_pressed is None:
                time.sleep(0.01)
                continue

            now = time.perf_counter()
            newly_pressed = sorted(curr_pressed - prev_pressed)
            newly_released = sorted(prev_pressed - curr_pressed)
            ls_moved = record_sticks and _stick_changed(prev_ls, curr_ls)
            rs_moved = record_sticks and _stick_changed(prev_rs, curr_rs)

            if newly_pressed or newly_released or ls_moved or rs_moved:
                if not started:
                    started = True
                    last_event_time = now
                else:
                    elapsed = now - last_event_time
                    if elapsed >= 0.001:
                        self._post_ui(self._append_text, f"WAIT {elapsed:.3f}\n")
                    last_event_time = now

                for btn in newly_pressed:
                    self._post_ui(self._append_text, f"PRESS {btn}\n")

                for btn in newly_released:
                    self._post_ui(self._append_text, f"RELEASE {btn}\n")

                if ls_moved:
                    self._post_ui(self._append_text, f"LSTICK {curr_ls[0]:.2f} {curr_ls[1]:.2f}\n")
                    prev_ls = curr_ls

                if rs_moved:
                    self._post_ui(self._append_text, f"RSTICK {curr_rs[0]:.2f} {curr_rs[1]:.2f}\n")
                    prev_rs = curr_rs

            prev_pressed = curr_pressed
            time.sleep(0.004)  # 約250Hzポーリング

        # 記録終了時に押しっぱなしのボタンや傾いたスティックがあれば自動で戻す
        need_cleanup = started and (prev_pressed or (record_sticks and (prev_ls != (0.0, 0.0) or prev_rs != (0.0, 0.0))))
        if need_cleanup:
            elapsed = time.perf_counter() - last_event_time
            if elapsed >= 0.001:
                self._post_ui(self._append_text, f"WAIT {elapsed:.3f}\n")
            for btn in sorted(prev_pressed):
                self._post_ui(self._append_text, f"RELEASE {btn}\n")
            if record_sticks and prev_ls != (0.0, 0.0):
                self._post_ui(self._append_text, "LSTICK 0.00 0.00\n")
            if record_sticks and prev_rs != (0.0, 0.0):
                self._post_ui(self._append_text, "RSTICK 0.00 0.00\n")

    def _append_text(self, line):
        self.text_area.insert(tk.END, line)
        if self.auto_scroll_var.get():
            self.text_area.see(tk.END)

    def _set_loop_count_var_silent(self, val):
        self._updating_loop_var = True
        try:
            self.loop_count_var.set(str(val))
        finally:
            self._updating_loop_var = False
        self._update_duration_label()

    def _refresh_live_loop_status_ui(self):
        """再生中・一時停止中にループ回数やループON/OFFが変更された際、進捗表示を即時更新する。"""
        if not self.is_playing:
            return
        with self._loop_lock:
            cur_enabled = self._live_loop_enabled
            cur_rem = self._live_loop_remaining
            cur_total = (self._live_completed_loops + cur_rem) if (cur_enabled and cur_rem > 0) else 0
        if self._play_progress is not None:
            line_num, loop_count, _, _ = self._play_progress
            self._play_progress = (line_num, loop_count, cur_enabled, cur_total)
        if not self._in_countdown:
            if self.is_paused:
                self._refresh_pause_status_label()
            else:
                self._restore_playing_status_label()
        self._update_mini_loop_label()

    def _on_loop_count_var_written(self, *_args):
        if not self._updating_loop_var and self.is_playing and self.loop_var.get():
            raw = self.loop_count_var.get().strip()
            if raw.isdigit():
                val = min(99999, int(raw))
                with self._loop_lock:
                    self._live_loop_enabled = True
                    self._live_loop_remaining = val
                self._refresh_live_loop_status_ui()
        self._update_duration_label()

    def _on_loop_spin_focus_out(self, _event=None):
        raw = self.loop_count_var.get().strip()
        if not raw.isdigit():
            if self.is_playing and self.loop_var.get():
                with self._loop_lock:
                    rem = self._live_loop_remaining
                self._set_loop_count_var_silent(rem)
            else:
                self._set_loop_count_var_silent(0)

    def adjust_loop_count(self, delta):
        """ループ回数を delta 分だけ増減する（再生中の動的変更にも対応）。"""
        if self.is_recording:
            return

        if self.is_playing:
            need_enable_ui = False
            changed = False
            with self._loop_lock:
                if not self._live_loop_enabled:
                    # 単発再生中にプラスされた場合、残り (1 + delta) 回のループ再生へ移行
                    if delta > 0:
                        self._live_loop_enabled = True
                        new_val = min(99999, 1 + delta)
                        self._live_loop_remaining = new_val
                        need_enable_ui = True
                        changed = True
                elif self._live_loop_remaining == 0:
                    # 無限ループ再生中にプラスされた場合、残り delta 回の回数指定ループへ移行
                    if delta > 0:
                        new_val = min(99999, delta)
                        self._live_loop_remaining = new_val
                        changed = True
                else:
                    # 回数指定ループ再生中: マイナス時は最低1（現在の周で終了）にクランプし、誤って0(無限)にしない
                    cur = self._live_loop_remaining
                    new_val = max(1, min(99999, cur + delta))
                    self._live_loop_remaining = new_val
                    changed = True

            if need_enable_ui and not self.loop_var.get():
                self.loop_var.set(True)
                self._on_toggle_loop(from_ui=False)
            if changed:
                self._set_loop_count_var_silent(new_val)
                self._refresh_live_loop_status_ui()
            return

        # 待機中の増減
        if not self.loop_var.get():
            if delta > 0:
                self.loop_var.set(True)
                self._set_loop_count_var_silent(min(99999, delta))
                self._on_toggle_loop(from_ui=False)
            return

        raw = self.loop_count_var.get().strip()
        try:
            cur = int(raw)
        except ValueError:
            cur = 0
        new_val = max(0, min(99999, cur + delta))
        # ミニモード（ループON/OFFチェックボックス非表示）で有限回数から0以下まで減らした場合はループOFF(残り:0)へ戻す
        if self.is_mini_mode and cur > 0 and cur + delta <= 0:
            self.loop_var.set(False)
            self._set_loop_count_var_silent(0)
            self._on_toggle_loop(from_ui=False)
            return
        self.loop_count_var.set(str(new_val))

    def _on_toggle_loop(self, from_ui=True):
        loop_on = bool(self.loop_var.get())
        state = "normal" if (loop_on and not self.is_recording) else "disabled"
        self.loop_count_spin.config(state=state)
        self.btn_loop_minus.config(state=state)
        self.btn_loop_plus.config(state=state)
        if from_ui and self.is_playing:
            raw = self.loop_count_var.get().strip()
            val = min(99999, int(raw)) if raw.isdigit() else 0
            with self._loop_lock:
                if loop_on:
                    self._live_loop_enabled = True
                    self._live_loop_remaining = val
                else:
                    self._live_loop_enabled = False
                    self._live_loop_remaining = 1
            self._refresh_live_loop_status_ui()
        self._update_duration_label()

    def _on_toggle_jitter(self):
        if self.jitter_var.get():
            self.jitter_ms_spin.config(state="normal")
        else:
            self.jitter_ms_spin.config(state="disabled")

    def _sync_passthrough_config(self):
        try:
            self._passthrough_enabled = bool(self.passthrough_var.get())
            self._passthrough_port = int(self.port_var.get())
            self._passthrough_mode = str(self.mode_var.get())
        except Exception:
            pass

    def _on_toggle_passthrough(self):
        if self.passthrough_var.get() and self.auto_swap_var.get():
            if not (self.is_playing or self.is_recording):
                self.auto_swap_var.set(False)
        self._sync_passthrough_config()
        if not (self.is_playing or self.is_recording):
            if self.passthrough_var.get():
                self._connect_virtual_gamepad()
            elif not self.auto_swap_var.get():
                self._release_all_virtual_buttons()

    def _on_toggle_auto_swap(self):
        if self.is_playing or self.is_recording:
            return
        if self.auto_swap_var.get():
            if self.passthrough_var.get():
                self.passthrough_var.set(False)
                self._sync_passthrough_config()
            # 自動入替ONの待機中は仮想パッドを切断し、物理パッドを1Pに保つ
            self._disconnect_virtual_gamepad()
        else:
            # 自動入替OFFなら従来通り仮想パッドを常時接続
            self._connect_virtual_gamepad()

    def _set_status_async(self, text, color="gray", respect_pause=False):
        def _apply():
            if respect_pause and self.is_paused:
                return
            self.state_label.config(text=text, foreground=color)
        self._post_ui(_apply)

    def _wait_xinput_slot0(self, want_connected, timeout=1.5, abort_on_stop=False):
        """ポート0 (1P) の接続状態が want_connected になるまで最大 timeout 秒待機する。"""
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            if abort_on_stop and self.stop_event.is_set():
                return False
            is_conn = get_xinput_state(0) is not None
            if is_conn == want_connected:
                return True
            time.sleep(0.05)
        return (get_xinput_state(0) is not None) == want_connected

    def _switch_to_virtual_1p(self):
        """
        物理パッドを一時無効化してポート0(1P)を空け、仮想パッドを1Pとして接続する。
        親デバイスが存在する場合は親のみを無効化し、子・孫デバイスの不整合を防ぐ。
        戻り値: (ok: bool, error_message: str | None)
        """
        self._device_swap_event.set()
        try:
            with self._device_lock:
                self._disconnect_virtual_gamepad()

                controllers, adapters = find_physical_gamepad_devices()
                disabled = []

                # 1) HID 層 (tier 1: XINPUT 互換 HID デバイス) → USB 子I/F (tier 2) の順に無効化し、
                #    ポート0が空いた時点で止める（tier 3 の XboxComposite 親はシステムデバイスで無効化不可）。
                for tier in (1, 2):
                    if self.stop_event.is_set() or get_xinput_state(0) is None:
                        break
                    tier_ids = [
                        iid for iid in controllers
                        if _device_tier(iid) == tier
                        # 再起動待ち(50)・重要システムデバイス(0xE0000231)で無効化できないと分かったものは時間の無駄なので飛ばす
                        and _LAST_PNP_RC.get(iid) not in (50, 3758096945)
                    ]
                    if not tier_ids:
                        continue
                    disabled_in_tier = False
                    for iid in tier_ids:
                        if self.stop_event.is_set():
                            break
                        ok, _ = set_pnp_device_enabled(iid, enable=False)
                        if ok:
                            disabled.append(iid)
                            disabled_in_tier = True
                            # ポート0が空いたら、この階層の残り（他パッド分など）は無効化しない
                            self._wait_xinput_slot0(want_connected=False, timeout=0.6, abort_on_stop=True)
                            if get_xinput_state(0) is None:
                                break
                    if disabled_in_tier:
                        self._wait_xinput_slot0(want_connected=False, timeout=1.2, abort_on_stop=True)

                # 2) まだポート0が空いていなければ無線アダプターも無効化（フォールバック）
                if not self.stop_event.is_set() and get_xinput_state(0) is not None and adapters:
                    for iid in adapters:
                        if self.stop_event.is_set():
                            break
                        ok, _ = set_pnp_device_enabled(iid, enable=False)
                        if ok:
                            disabled.append(iid)
                    self._wait_xinput_slot0(want_connected=False, timeout=1.5, abort_on_stop=True)

                self.disabled_device_ids = disabled
                _dbg(f"switch: disabled={disabled}, stop={self.stop_event.is_set()}")
                if self.stop_event.is_set():
                    return False, None

                # 3) 仮想コントローラーを接続して1Pとして認識させる
                if not self._connect_virtual_gamepad():
                    return False, self.vgamepad_error or "仮想コントローラーの接続に失敗しました。"

                self._wait_xinput_slot0(want_connected=True, timeout=1.5, abort_on_stop=True)
                if self.stop_event.is_set():
                    return False, None
                # 仮想パッドが実際にポート0(1P)へ入ったかを確認する（入らなければ物理パッドが1Pのままになるため失敗扱い）
                virt_slot = self._virtual_xinput_slot
                if virt_slot is not None:
                    landed = virt_slot == 0
                else:
                    landed = get_xinput_state(0) is not None
                _dbg(f"switch: virtual slot={virt_slot}, landed_on_1p={landed}")
                if not landed:
                    # 無効化済みの物理パッドは呼び出し側の復帰処理（swapped フラグ）で戻される
                    return False, self._t("err_swap_slot")
                # ゲーム側が新しい1Pコントローラーを認識するための待機
                self._precise_wait(0.7)
                return True, None
        finally:
            self._device_swap_event.clear()

    def _enable_and_wait_physical_1p(self, extra_ids=None):
        """
        無効化されている物理パッドを親→子の順に再有効化し、
        XInput ポート0 (1P) に復帰するまで確実に待機・必要に応じて再起動する。
        戻り値: 操作対象になったデバイス件数
        """
        known = set(extra_ids or [])
        # 記録がある場合は pnputil の列挙(約1秒)を省いて高速化。記録が無い時だけ列挙する
        targets = sorted(
            known if known else set(find_disabled_gamepad_devices()),
            key=lambda x: (-_device_tier(x), x),
        )
        restored = 0
        for idx, iid in enumerate(targets):
            ok, _ = set_pnp_device_enabled(iid, enable=True)
            if ok:
                restored += 1
            # 親デバイスを有効化した直後は子デバイスの再列挙を少し待つ
            if _device_tier(iid) >= 2 and idx < len(targets) - 1:
                time.sleep(0.3)

        # 「再起動待ち」(rc=50) や幽霊状態 (rc=1167) でまだ実体化していない場合は、待たずに親の再列挙へ進む
        if any(_LAST_PNP_RC.get(iid) in (50, 1167) for iid in targets) and get_xinput_state(0) is None:
            _dbg("enable needs parent restart (rc=50/1167); skip waiting")
            return restored

        # stop_event が立っていても（停止ボタン・終了時）復帰完了まで必ず待つ（復帰し次第すぐ抜ける）
        if self._wait_xinput_slot0(want_connected=True, timeout=3.5, abort_on_stop=False):
            return restored

        # 遅れて現れた無効状態の関連デバイスがあれば追加で有効化
        for iid in find_disabled_gamepad_devices():
            ok, _ = set_pnp_device_enabled(iid, enable=True)
            if ok:
                restored += 1
        if self._wait_xinput_slot0(want_connected=True, timeout=2.0, abort_on_stop=False):
            return restored

        return restored

    def _recover_stuck_gamepad(self, extra_ids=None):
        """
        再起動保留 (rc=50) 等から、ノード削除 (/remove-device) を使わずに安全に復帰を試みる。
        ※ Tier 3 (XboxComposite 本体親: PID_0B12 / PID_02D1 等) に restart-device をかけると
           USB電源が切れずコントローラー側の GIP ハンドシェイクが途絶して XInput 子デバイスが消えるため、
           Tier 1 (HID) と Tier 2 (&IG_ 子I/F) のみを対象にする。
        """
        def _scan():
            try:
                res = subprocess.run(
                    ["pnputil", "/scan-devices"],
                    capture_output=True, text=True, encoding="cp932", errors="replace",
                    creationflags=CREATE_NO_WINDOW,
                )
                _dbg(f"pnputil /scan-devices -> rc={res.returncode}")
            except OSError as e:
                _dbg(f"pnputil /scan-devices error {e}")

        controllers, _ = find_physical_gamepad_devices()
        for tier in (1, 2):
            for iid in sorted(controllers):
                if _device_tier(iid) == tier:
                    ok, _ = restart_pnp_device(iid)
                    _dbg(f"restart-device (tier {tier}) {iid} -> ok={ok}")
        _scan()
        time.sleep(0.3)
        for iid in sorted(set(extra_ids or []) | set(find_disabled_gamepad_devices()), key=lambda x: (-_device_tier(x), x)):
            set_pnp_device_enabled(iid, enable=True)
        return self._wait_xinput_slot0(want_connected=True, timeout=3.0, abort_on_stop=False)

    def _atexit_restore(self):
        """異常終了時の安全網。通常終了（_on_close）で復帰済みなら何もしない。"""
        if not self._closed_normally:
            self._restore_physical_1p()

    def _restore_physical_1p(self):
        """仮想パッドを切断し、無効化していた物理パッドを親→子の順に再有効化して1Pに戻す。
        入れ替えを行っておらず仮想パッドも無い場合は、待機せずに即座に戻る。"""
        self._device_swap_event.set()
        try:
            with self._device_lock:
                disabled_snapshot = list(self.disabled_device_ids)
                # 記録がある時だけ pnputil 列挙を行う（記録も仮想パッドも無ければ列挙も待機も不要）
                pending = disabled_snapshot or find_disabled_gamepad_devices()
                if not pending and self.gamepad_out is None:
                    _dbg("restore skipped: nothing disabled and no virtual pad")
                    return
                t0 = time.perf_counter()
                _dbg(f"restore start: snapshot={disabled_snapshot}, virtual={self.gamepad_out is not None}")

                # 1) 仮想パッドを切断する。物理パッドを無効化していた時だけ、ポート0が空くまで待つ
                self._disconnect_virtual_gamepad()
                if disabled_snapshot:
                    freed = self._wait_xinput_slot0(want_connected=False, timeout=2.0, abort_on_stop=False)
                    _dbg(f"virtual removed, slot0 freed={freed} ({time.perf_counter() - t0:.2f}s)")
                else:
                    _dbg("virtual removed (no physical pad was disabled, slot wait skipped)")

                # 2) 物理パッドを再有効化し、1P復帰を確認する
                recovered = False
                if pending:
                    self._enable_and_wait_physical_1p(disabled_snapshot)
                    recovered = get_xinput_state(0) is not None
                    _dbg(f"enable done: slot0={recovered} ({time.perf_counter() - t0:.2f}s)")
                    if not recovered:
                        recovered = self._recover_stuck_gamepad(disabled_snapshot)
                        _dbg(f"recover stuck: slot0={recovered} ({time.perf_counter() - t0:.2f}s)")
                else:
                    recovered = True

                # 復帰を確認できた時は記録を消す。失敗時は無効デバイスだけ残し、次回の停止／終了で再試行する
                self.disabled_device_ids = [] if recovered else list(find_disabled_gamepad_devices())
                _dbg(f"restore end: recovered={recovered} ({time.perf_counter() - t0:.2f}s)")
        finally:
            self._device_swap_event.clear()

    def manual_restore_physical_pad(self):
        """万が一物理パッドが無効化されたまま／未接続になった場合の手動復帰ボタン。"""
        if self.is_playing:
            self.stop_all()
            return
        if self.is_recording or self._is_restoring:
            return
        if not self.is_admin_user:
            messagebox.showwarning(
                self._t("warn_admin_title"),
                self._t("warn_admin_restore"),
                parent=self._dialog_parent(),
            )
            return

        self._is_restoring = True
        auto_swap = bool(self.auto_swap_var.get())

        def _on_restore_done(restored):
            self._is_restoring = False
            if not self.is_playing and not self.is_recording:
                self.state_label.config(
                    text=self._t("idle"),
                    foreground="#aaaaaa" if self.dark_mode_var.get() else "#555555",
                )
            messagebox.showinfo(
                self._t("restore_done_title"),
                self._t("restore_done_msg", count=restored) if restored > 0 else self._t("restore_none_msg"),
                parent=self._dialog_parent(),
            )

        def _worker():
            restored = 0
            self._device_swap_event.set()
            try:
                self._set_status_async(self._t("restoring_pad"), "#007bff")
                self._disconnect_virtual_gamepad()
                self._wait_xinput_slot0(want_connected=False, timeout=2.0, abort_on_stop=False)
                time.sleep(0.3)
                with self._device_lock:
                    disabled_snapshot = list(self.disabled_device_ids)
                    has_disabled = bool(disabled_snapshot or find_disabled_gamepad_devices())
                    restored = self._enable_and_wait_physical_1p(disabled_snapshot) if has_disabled else 0
                    if get_xinput_state(0) is None:
                        # 2P以降に物理パッドが残っている場合は HID 層 (tier 1) だけ再起動して 1P へ詰める
                        other_connected = any(get_xinput_raw_gamepad(s) is not None for s in (1, 2, 3))
                        if other_connected:
                            controllers, _ = find_physical_gamepad_devices()
                            for iid in controllers:
                                if _device_tier(iid) == 1:
                                    ok, _ = restart_pnp_device(iid)
                                    if ok:
                                        restored += 1
                            self._wait_xinput_slot0(want_connected=True, timeout=2.0, abort_on_stop=False)
                        elif has_disabled:
                            if self._recover_stuck_gamepad(disabled_snapshot):
                                restored = max(restored, 1)
                    self.disabled_device_ids = []
                if not auto_swap:
                    self._connect_virtual_gamepad()
            finally:
                self._device_swap_event.clear()
                self._post_ui(_on_restore_done, restored)

        t = threading.Thread(target=_worker, daemon=True)
        self._active_worker = t
        t.start()

    def start_playing(self):
        if self.is_recording or self.is_playing or self._is_restoring:
            return
        dlg_parent = self._dialog_parent()
        if not HAS_VGAMEPAD:
            messagebox.showerror(self._t("err_play_title"), self._t("err_no_vgamepad"), parent=dlg_parent)
            return

        auto_swap = self.auto_swap_var.get()
        if auto_swap and not self.is_admin_user:
            messagebox.showwarning(self._t("warn_admin_title"), self._t("warn_admin_swap"), parent=dlg_parent)
            return

        if not auto_swap and not self._connect_virtual_gamepad():
            messagebox.showerror(
                self._t("err_play_title"),
                self.vgamepad_error or self._t("err_virtual_connect"),
                parent=dlg_parent,
            )
            return

        raw_text = self.text_area.get("1.0", tk.END)
        try:
            commands = parse_macro_text(raw_text)
        except ValueError as e:
            messagebox.showerror(self._t("err_syntax_title"), str(e), parent=dlg_parent)
            return

        if not commands:
            messagebox.showinfo(self._t("info_title"), self._t("info_no_cmd"), parent=dlg_parent)
            return

        unmapped = sorted(
            {
                arg
                for _, cmd, arg in commands
                if cmd in ("PRESS", "RELEASE")
                and isinstance(arg, str)
                and arg.startswith("BTN")
                and arg[3:].isdigit()
                and int(arg[3:]) > 12
            }
        )
        if unmapped:
            messagebox.showwarning(
                self._t("warn_unmapped_title"),
                self._t("warn_unmapped_msg", btns=", ".join(unmapped)),
                parent=dlg_parent,
            )

        loop = self.loop_var.get()
        loop_limit = 1
        if loop:
            raw_count = self.loop_count_var.get().strip()
            try:
                loop_limit = int(raw_count)
                if loop_limit < 0:
                    raise ValueError
            except ValueError:
                messagebox.showerror(self._t("err_input_title"), self._t("err_loop_count"), parent=dlg_parent)
                return

        jitter_sec = 0.0
        if self.jitter_var.get():
            raw_jitter = self.jitter_ms_var.get().strip()
            try:
                jitter_ms = int(raw_jitter)
                if jitter_ms < 0:
                    raise ValueError
                jitter_sec = jitter_ms / 1000.0
            except ValueError:
                if loop:
                    messagebox.showerror(self._t("err_input_title"), self._t("err_jitter"), parent=dlg_parent)
                    return

        raw_cd = self.countdown_var.get().strip() or "0"
        try:
            countdown_sec = float(raw_cd)
            if countdown_sec < 0 or not math.isfinite(countdown_sec):
                raise ValueError
        except ValueError:
            messagebox.showerror(self._t("err_input_title"), self._t("err_countdown"), parent=dlg_parent)
            return

        with self._loop_lock:
            self._live_completed_loops = 0
            if loop:
                self._live_loop_enabled = True
                self._live_loop_remaining = loop_limit
            else:
                self._live_loop_enabled = False
                self._live_loop_remaining = 1

        self.is_playing = True
        self.is_paused = False
        self._play_progress = None
        self.stop_event.clear()
        self.pause_event.clear()
        self._update_buttons_state(True)
        if countdown_sec > 0:
            self.state_label.config(
                text=self._t("countdown_status", sec=int(countdown_sec) if countdown_sec.is_integer() else f"{countdown_sec:.1f}"),
                foreground="#e0a800",
            )
        else:
            self.state_label.config(
                text=self._t("switching_virtual") if auto_swap else self._t("playing_status"),
                foreground="#007bff" if auto_swap else "#28a745",
            )

        t = threading.Thread(
            target=self._play_worker,
            args=(commands, loop, loop_limit, auto_swap, jitter_sec, countdown_sec),
            daemon=True,
        )
        self._active_worker = t
        t.start()

    def _precise_wait(self, seconds, pauseable=False, on_pause=None, on_resume=None):
        remaining = float(seconds)
        last = time.perf_counter()
        while remaining > 0 and not self.stop_event.is_set():
            if pauseable and self.pause_event.is_set():
                if on_pause is not None:
                    on_pause()
                while self.pause_event.is_set() and not self.stop_event.is_set():
                    self.stop_event.wait(0.02)
                if self.stop_event.is_set():
                    return
                if on_resume is not None:
                    on_resume()
                last = time.perf_counter()
                continue
            now = time.perf_counter()
            remaining -= now - last
            last = now
            if remaining <= 0:
                break
            time.sleep(min(0.005, remaining))

    def _apply_virtual_state(self, held_buttons, lt_val, rt_val, lstick, rstick):
        """一時停止解除時に、停止直前のボタン・トリガー・スティック状態を復元する。"""
        with self._vgamepad_lock:
            if not self.gamepad_out:
                return
            try:
                for target in held_buttons:
                    if target in VG_BUTTON_MAP:
                        self.gamepad_out.press_button(button=VG_BUTTON_MAP[target])
                self.gamepad_out.left_trigger_float(value_float=lt_val)
                self.gamepad_out.right_trigger_float(value_float=rt_val)
                self.gamepad_out.left_joystick_float(x_value_float=lstick[0], y_value_float=lstick[1])
                self.gamepad_out.right_joystick_float(x_value_float=rstick[0], y_value_float=rstick[1])
                self.gamepad_out.update()
            except Exception:
                pass

    def _release_all_virtual_buttons(self):
        with self._vgamepad_lock:
            if not self.gamepad_out:
                return
            try:
                for btn_code in VG_BUTTON_MAP.values():
                    self.gamepad_out.release_button(button=btn_code)
                self.gamepad_out.left_trigger_float(value_float=0.0)
                self.gamepad_out.right_trigger_float(value_float=0.0)
                self.gamepad_out.left_joystick_float(x_value_float=0.0, y_value_float=0.0)
                self.gamepad_out.right_joystick_float(x_value_float=0.0, y_value_float=0.0)
                self.gamepad_out.update()
            except Exception:
                pass

    def _highlight_line(self, line_num, loop_count=1, is_loop=False, loop_limit=0, reset_scroll=False):
        """実行中の行をハイライトし、自動スクロールする（UIスレッドから実行）。"""
        if not self.is_playing:
            return
        with self._loop_lock:
            is_loop = self._live_loop_enabled
            cur_rem = self._live_loop_remaining
            loop_limit = (self._live_completed_loops + cur_rem) if (is_loop and cur_rem > 0) else 0
        self._play_progress = (line_num, loop_count, is_loop, loop_limit)
        self.text_area.tag_remove("current_line", "1.0", tk.END)
        start_idx = f"{line_num}.0"
        end_idx = f"{line_num + 1}.0"
        self.text_area.tag_add("current_line", start_idx, end_idx)

        if self.auto_scroll_var.get():
            if reset_scroll:
                self.text_area.yview_moveto(0.0)
                self.text_area.see(start_idx)
            else:
                self.text_area.see(f"{line_num + 3}.0")
                self.text_area.see(start_idx)

        if self.is_paused:
            self._refresh_pause_status_label()
            return

        if is_loop:
            if loop_limit > 0:
                self.state_label.config(
                    text=self._t("playing_loop_lim", loop=loop_count, limit=loop_limit, line=line_num),
                    foreground="#28a745",
                )
            else:
                self.state_label.config(
                    text=self._t("playing_loop_inf", loop=loop_count, line=line_num),
                    foreground="#28a745",
                )
        else:
            self.state_label.config(
                text=self._t("playing_line", line=line_num),
                foreground="#28a745",
            )

    def _clear_highlight(self):
        self.text_area.tag_remove("current_line", "1.0", tk.END)

    def _sync_loop_vars_from_live(self):
        """ワーカースレッド側の1周完了結果を UI の回数変数・チェック状態へ安全に反映する。"""
        with self._loop_lock:
            live_en = self._live_loop_enabled
            live_rem = self._live_loop_remaining
        self._set_loop_count_var_silent(live_rem)
        if not live_en and self.loop_var.get():
            self.loop_var.set(False)
            self._on_toggle_loop(from_ui=False)
        self._update_mini_loop_label()

    def _play_worker(self, commands, loop, loop_limit=0, auto_swap=False, jitter_sec=0.0, countdown_sec=0.0):
        loop_count = 0
        swapped = False
        held_buttons = set()
        lt_val = 0.0
        rt_val = 0.0
        lstick = (0.0, 0.0)
        rstick = (0.0, 0.0)

        def _on_pause():
            nonlocal swapped
            self._release_all_virtual_buttons()
            if auto_swap and swapped:
                self._set_status_async(self._t("restoring_physical"), "#007bff")
                try:
                    self._restore_physical_1p()
                except Exception:
                    pass
                self._disconnect_virtual_gamepad()
                swapped = False
                if self.is_paused and not self.stop_event.is_set():
                    self._post_ui(self._refresh_pause_status_label)

        def _on_resume():
            nonlocal swapped
            if self.stop_event.is_set():
                return
            if auto_swap and not swapped:
                self._set_status_async(self._t("switching_virtual"), "#007bff")
                swapped = True
                ok, err = self._switch_to_virtual_1p()
                if not ok:
                    self.stop_event.set()
                    if err:
                        self._post_ui(
                            lambda e=err: messagebox.showerror(
                                self._t("err_swap_title"), e, parent=self._dialog_parent()
                            )
                        )
                    return
            self._apply_virtual_state(held_buttons, lt_val, rt_val, lstick, rstick)
            if not self.stop_event.is_set():
                self._post_ui(self._restore_playing_status_label)

        def _wait_if_paused():
            if not self.pause_event.is_set():
                return
            _on_pause()
            while self.pause_event.is_set() and not self.stop_event.is_set():
                self.stop_event.wait(0.02)
            if not self.stop_event.is_set():
                _on_resume()

        try:
            # 開始前カウントダウン
            if countdown_sec > 0:
                self._in_countdown = True
                try:
                    rem = float(countdown_sec)
                    last = time.perf_counter()
                    while rem > 0 and not self.stop_event.is_set():
                        if self.pause_event.is_set():
                            while self.pause_event.is_set() and not self.stop_event.is_set():
                                self.stop_event.wait(0.02)
                            if self.stop_event.is_set():
                                return
                            last = time.perf_counter()
                            continue
                        now = time.perf_counter()
                        rem -= now - last
                        last = now
                        if rem <= 0:
                            break
                        disp = int(rem) + 1 if rem >= 1.0 else round(rem, 1)
                        self._set_status_async(self._t("countdown_status", sec=disp), "#e0a800", respect_pause=True)
                        time.sleep(min(0.1, rem))
                    if self.stop_event.is_set():
                        return
                finally:
                    self._in_countdown = False

            if auto_swap:
                self._set_status_async(self._t("switching_virtual"), "#007bff")
                swapped = True
                ok, err = self._switch_to_virtual_1p()
                if not ok:
                    if err:
                        self._post_ui(
                            lambda e=err: messagebox.showerror(
                                self._t("err_swap_title"), e, parent=self._dialog_parent()
                            )
                        )
                    return
            else:
                # 中継モード等で押されていたボタンを一旦リセットしてからマクロを開始する
                self._release_all_virtual_buttons()

            while not self.stop_event.is_set():
                loop_count += 1
                for idx, (line_num, cmd, arg) in enumerate(commands):
                    _wait_if_paused()
                    if self.stop_event.is_set():
                        break
                    with self._loop_lock:
                        cur_loop = self._live_loop_enabled
                        cur_rem = self._live_loop_remaining
                        cur_limit = (self._live_completed_loops + cur_rem) if (cur_loop and cur_rem > 0) else 0
                    self._schedule_highlight(
                        line_num,
                        loop_count,
                        cur_loop,
                        cur_limit,
                        idx == 0,
                    )
                    if cmd == "WAIT":
                        use_jitter = cur_loop and jitter_sec > 0.0
                        wait_sec = arg + random.uniform(0.0, jitter_sec) if use_jitter else arg
                        self._precise_wait(wait_sec, pauseable=True, on_pause=_on_pause, on_resume=_on_resume)
                    elif cmd == "PRESS":
                        target = DINPUT_TO_XBOX.get(arg, arg)
                        with self._vgamepad_lock:
                            if self.gamepad_out is None:
                                break
                            if target == "LT":
                                lt_val = 1.0
                                self.gamepad_out.left_trigger_float(value_float=1.0)
                            elif target == "RT":
                                rt_val = 1.0
                                self.gamepad_out.right_trigger_float(value_float=1.0)
                            elif target in VG_BUTTON_MAP:
                                held_buttons.add(target)
                                self.gamepad_out.press_button(button=VG_BUTTON_MAP[target])
                            self.gamepad_out.update()
                    elif cmd == "RELEASE":
                        target = DINPUT_TO_XBOX.get(arg, arg)
                        with self._vgamepad_lock:
                            if self.gamepad_out is None:
                                break
                            if target == "LT":
                                lt_val = 0.0
                                self.gamepad_out.left_trigger_float(value_float=0.0)
                            elif target == "RT":
                                rt_val = 0.0
                                self.gamepad_out.right_trigger_float(value_float=0.0)
                            elif target in VG_BUTTON_MAP:
                                held_buttons.discard(target)
                                self.gamepad_out.release_button(button=VG_BUTTON_MAP[target])
                            self.gamepad_out.update()
                    elif cmd == "LSTICK":
                        x, y = arg
                        lstick = (x, y)
                        with self._vgamepad_lock:
                            if self.gamepad_out is None:
                                break
                            self.gamepad_out.left_joystick_float(x_value_float=x, y_value_float=y)
                            self.gamepad_out.update()
                    elif cmd == "RSTICK":
                        x, y = arg
                        rstick = (x, y)
                        with self._vgamepad_lock:
                            if self.gamepad_out is None:
                                break
                            self.gamepad_out.right_joystick_float(x_value_float=x, y_value_float=y)
                            self.gamepad_out.update()

                if self.stop_event.is_set():
                    break

                should_break = False
                need_ui_sync = False
                with self._loop_lock:
                    self._live_completed_loops = loop_count
                    if not self._live_loop_enabled:
                        self._live_loop_remaining = 0
                        should_break = True
                    elif self._live_loop_remaining > 0:
                        self._live_loop_remaining = max(0, self._live_loop_remaining - 1)
                        need_ui_sync = True
                        if self._live_loop_remaining <= 0:
                            self._live_loop_enabled = False
                            should_break = True
                    cur_loop_after = self._live_loop_enabled

                if need_ui_sync:
                    self._post_ui(self._sync_loop_vars_from_live)

                if should_break:
                    break

                # ループ折り返し時にもランダムな微小待機を入れて周回間隔をずらす
                if not self.stop_event.is_set() and cur_loop_after and jitter_sec > 0.0:
                    self._precise_wait(
                        random.uniform(0.0, jitter_sec),
                        pauseable=True,
                        on_pause=_on_pause,
                        on_resume=_on_resume,
                    )
        except Exception:
            pass
        finally:
            try:
                self._release_all_virtual_buttons()
            except Exception:
                pass
            if auto_swap and swapped:
                self._set_status_async(self._t("restoring_physical"), "#007bff")
                try:
                    self._restore_physical_1p()
                except Exception:
                    pass
                # 自動入替ONのときは、物理パッドが未接続だった場合も仮想パッドを切断して元の状態に戻す
                self._disconnect_virtual_gamepad()
            self._post_ui(self._on_worker_finished)

    def stop_all(self):
        self.stop_event.set()
        self.pause_event.clear()

    def _on_worker_finished(self):
        self.is_recording = False
        self.is_playing = False
        self.is_paused = False
        self._in_countdown = False
        self._play_progress = None
        with self._highlight_lock:
            self._pending_highlight = None
        self.pause_event.clear()
        self._clear_highlight()
        if not self.loop_count_var.get().strip().isdigit():
            self._set_loop_count_var_silent(0)
        self._update_buttons_state(False)
        self._update_duration_label()
        self._update_window_title()
        self.state_label.config(
            text=self._t("idle"),
            foreground="#aaaaaa" if self.dark_mode_var.get() else "#555555",
        )

    def save_file(self):
        if not self.current_file:
            return self.save_file_as()
        dlg_parent = self._dialog_parent()
        try:
            with open(self.current_file, "w", encoding="utf-8") as f:
                f.write(self.text_area.get("1.0", "end-1c"))
            self._mark_saved()
            self.file_label.config(text=self._t("current_file", path=self.current_file))
            messagebox.showinfo(
                self._t("save_done_title"),
                self._t("save_done_msg", path=self.current_file),
                parent=dlg_parent,
            )
            return True
        except OSError as e:
            messagebox.showerror(self._t("save_err_title"), str(e), parent=dlg_parent)
            return False

    def save_file_as(self):
        path = filedialog.asksaveasfilename(
            title=self._t("dlg_save_title"),
            defaultextension=".txt",
            filetypes=[(self._t("ft_txt"), "*.txt"), (self._t("ft_all"), "*.*")],
            initialfile=os.path.basename(self.current_file),
            parent=self._dialog_parent(),
        )
        if path:
            self.current_file = path
            return self.save_file()
        return False

    def load_file(self):
        if self.is_recording or self.is_playing:
            return
        if not self._confirm_save_if_dirty():
            return
        dlg_parent = self._dialog_parent()
        path = filedialog.askopenfilename(
            title=self._t("dlg_open_title"),
            filetypes=[(self._t("ft_txt"), "*.txt"), (self._t("ft_all"), "*.*")],
            parent=dlg_parent,
        )
        if path:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    content = f.read()
                self.text_area.delete("1.0", tk.END)
                self.text_area.insert("1.0", content)
                self.current_file = path
                self.file_label.config(text=self._t("current_file", path=self.current_file))
                self._mark_saved()
                self._update_duration_label()
            except OSError as e:
                messagebox.showerror(self._t("load_err_title"), str(e), parent=dlg_parent)

    def open_in_notepad(self):
        dlg_parent = self._dialog_parent()
        try:
            if not os.path.exists(self.current_file):
                with open(self.current_file, "w", encoding="utf-8") as f:
                    f.write(self.text_area.get("1.0", "end-1c"))
                self._mark_saved()
            else:
                if messagebox.askyesno(self._t("notepad_title"), self._t("notepad_msg"), parent=dlg_parent):
                    with open(self.current_file, "w", encoding="utf-8") as f:
                        f.write(self.text_area.get("1.0", "end-1c"))
                    self._mark_saved()
            subprocess.Popen(["notepad.exe", self.current_file])
        except OSError as e:
            messagebox.showerror(self._t("save_err_title"), str(e), parent=dlg_parent)

    def _on_toggle_keep_awake(self):
        self._keep_awake_flag = bool(self.keep_awake_var.get())
        set_system_keep_awake(self._keep_awake_flag)

    def _passthrough_worker(self):
        """待機中・一時停止中・記録中に物理パッドの入力を仮想パッドへリアルタイム中継する。"""
        last_sent = None
        neutral = (0, 0, 0, 0, 0, 0, 0)
        while not self._closing_event.is_set():
            # マクロ再生実行中（一時停止でない）やPnP切替中は干渉しない
            if (
                not self._passthrough_enabled
                or (self.is_playing and not self.is_paused)
                or self._device_swap_event.is_set()
            ):
                if last_sent is not None and not self.is_playing:
                    self._release_all_virtual_buttons()
                last_sent = None
                self._closing_event.wait(0.03)
                continue

            vslot = self._get_virtual_xinput_slot()
            if vslot is None and HAS_VGAMEPAD and not self._device_swap_event.is_set():
                self._connect_virtual_gamepad()
                vslot = self._get_virtual_xinput_slot()

            port = self._passthrough_port
            mode = self._passthrough_mode
            raw = None

            if mode != "DirectInput":
                target_slot = port
                if vslot is not None and port == vslot:
                    target_slot = None
                    for s in range(4):
                        if s != vslot and get_xinput_raw_gamepad(s) is not None:
                            target_slot = s
                            break
                if target_slot is not None:
                    raw = get_xinput_raw_gamepad(target_slot)

            if raw is None and mode != "XInput" and not (vslot is not None and port == vslot):
                di = get_directinput_state_full(port)
                if di is not None:
                    pressed, ls, rs = di
                    w_btns = 0
                    lt = 0
                    rt = 0
                    for b in pressed:
                        mapped = DINPUT_TO_XBOX.get(b, b)
                        if mapped == "LT":
                            lt = 255
                        elif mapped == "RT":
                            rt = 255
                        elif mapped in BUTTON_MASKS:
                            w_btns |= BUTTON_MASKS[mapped]
                    raw = (
                        w_btns,
                        lt,
                        rt,
                        int(round(ls[0] * 32767)),
                        int(round(ls[1] * 32767)),
                        int(round(rs[0] * 32767)),
                        int(round(rs[1] * 32767)),
                    )

            if raw is None:
                if last_sent not in (None, neutral):
                    self._release_all_virtual_buttons()
                    last_sent = neutral
                self._closing_event.wait(0.05)
                continue

            if raw != last_sent:
                with self._vgamepad_lock:
                    pad = self.gamepad_out
                    if pad is not None:
                        try:
                            rep = pad.report
                            rep.wButtons = raw[0]
                            rep.bLeftTrigger = raw[1]
                            rep.bRightTrigger = raw[2]
                            rep.sThumbLX = raw[3]
                            rep.sThumbLY = raw[4]
                            rep.sThumbRX = raw[5]
                            rep.sThumbRY = raw[6]
                            pad.update()
                            last_sent = raw
                        except Exception:
                            pass

            time.sleep(0.004)

    def _keepalive_worker(self):
        """起動中、定期的に XInput パッドへ微小信号を送って自動電源オフを防ぐ。"""
        interval_sec = 180  # 3分ごと（Xbox無線パッドの約15分スリープ対策）
        while not self._closing_event.wait(interval_sec):
            if not self._keep_awake_flag:
                continue
            if self.is_recording or self._device_swap_event.is_set():
                continue
            try:
                send_xinput_keepalive(self._closing_event)
            except Exception:
                pass

    def _on_close(self):
        if not self._confirm_save_if_dirty():
            return
        self._save_window_state()
        self._closing_event.set()
        for aid in (self._drain_after_id, self._poll_after_id):
            if aid is not None:
                try:
                    self.root.after_cancel(aid)
                except Exception:
                    pass
        self._drain_after_id = None
        self._poll_after_id = None
        self.stop_event.set()
        self.pause_event.clear()
        worker = self._active_worker
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=5.0)
        set_system_keep_awake(False)
        self._restore_physical_1p()
        self._disconnect_virtual_gamepad()
        self._closed_normally = True
        if self.mini_win is not None:
            try:
                self.mini_win.destroy()
            except Exception:
                pass
            self.mini_win = None
        self.root.destroy()


if __name__ == "__main__":
    root = tk.Tk()
    app = GamepadMacroApp(root)
    root.mainloop()
