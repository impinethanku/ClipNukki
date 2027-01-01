"""ClipNukki: 트레이 아이콘을 더블클릭하면 클립보드 이미지의 배경을 지우고 다시 클립보드에 넣는다.

- 모델: BiRefNet (MIT). 처음 쓸 때 %LOCALAPPDATA%\\ClipNukki\\models (설정에서 바꿀 수 있음)에 내려받는다.
  기본은 Lite(화면 이름 "기본")이며 메뉴나 설정 창에서 General("고품질")을 고를 수 있다.
- 전처리·후처리는 rembg의 BiRefNet 세션과 같다(1024x1024, ImageNet 정규화, sigmoid).
- 클립보드에는 PNG(투명), DIBV5(투명), DIB(흰 배경)를 같이 넣는다. 앱마다 읽는 형식이 달라서다.
"""
import ctypes
import hashlib
import io
import shutil
import socket
import json
import os
import re
import struct
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.request
import winreg
from contextlib import contextmanager, suppress
from ctypes import windll, wintypes

import pywintypes
import win32api
import win32clipboard as wcb
import win32con
import win32event
import win32gui
import winerror
from win32com.shell import shell, shellcon
import pythoncom
from PIL import BmpImagePlugin, Image, ImageChops, ImageDraw, ImageOps, UnidentifiedImageError

APP = "ClipNukki"
DATA = os.path.join(os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), APP)
DEFAULT_MODELS_DIR = os.path.join(DATA, "models")
PERSONAL_DIR = globals().get("PERSONAL_DIR")
LOG = os.path.join(PERSONAL_DIR or DATA, "clipnukki.log")
CONFIG = os.path.join(PERSONAL_DIR or DATA, "config.json")
VERIFIED = os.path.join(PERSONAL_DIR or DATA, "models_verified.json")
DISK_MARGIN = 64 * 1024 * 1024
BUNDLE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
ICON = os.path.join(BUNDLE, "clipnukki.ico")

MODELS = {
    "lite": {
        "file": "birefnet-general-lite.onnx",
        "url": "https://github.com/danielgatis/rembg/releases/download/v0.0.0/BiRefNet-general-bb_swin_v1_tiny-epoch_232.onnx",
        "md5": "4fab47adc4ff364be1713e97b7e66334",
        "bytes": 224_005_088,
        "mem_gb": 6,  # 2026-12-06 실측 최대 작업 집합 5.9GB(1920x1080, CPU)
    },
    "general": {
        "file": "birefnet-general.onnx",
        "url": "https://github.com/danielgatis/rembg/releases/download/v0.0.0/BiRefNet-general-epoch_244.onnx",
        "md5": "7a35a0141cbbc80de11d9c9a28f52697",
        "bytes": 972_666_916,
        "mem_gb": 7,  # 같은 조건 6.7GB
    },
}

WM_TRAY = win32con.WM_USER + 20
NIN_BALLOONUSERCLICK = win32con.WM_USER + 5
ID_RUN, ID_QUIT, ID_LITE, ID_GENERAL = 1001, 1002, 1003, 1004
ID_SETTINGS, ID_ORIGINAL = 1009, 1010
WM_CLIPBOARDUPDATE = 0x031D
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
PERSONAL_LNK = "클립보드 누끼.lnk"
LANGUAGE_IDS = {1006: "auto", 1007: "en", 1008: "ko"}
IDLE_UNLOAD = 5 * 60
DONE_SECONDS = 2  # 완료 아이콘을 보여 주는 시간
# 단축키는 설정에 (MOD_ALT 1 | MOD_CONTROL 2 | MOD_SHIFT 4) << 8 | 가상 키 하나의 정수로 적는다
HOTKEY_MODS = ((2, win32con.VK_CONTROL, "Ctrl"), (1, win32con.VK_MENU, "Alt"), (4, win32con.VK_SHIFT, "Shift"))
HOTKEY_KEYS = {ord(c): c for c in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"}
HOTKEY_KEYS.update({win32con.VK_F1 + n: f"F{n + 1}" for n in range(24)})
# 복사, 저장, 찾기, 창 닫기, 확대 되돌리기처럼 대부분의 앱이 쓰는 짝
COMMON_HOTKEYS = {2 << 8 | ord(c) for c in "ABCFHINOPRSTUVWXYZ0"} | {6 << 8 | ord(c) for c in "STVZ"} | {
    1 << 8 | win32con.VK_F4, 2 << 8 | win32con.VK_F4, 4 << 8 | win32con.VK_F10}
PNG_FORMAT = wcb.RegisterClipboardFormat("PNG")

EN = {
    "title": "ClipNukki",
    "tip": "ClipNukki: double-click to remove the background",
    "welcome": "Copy an image, then double-click this icon.\n{model} downloads {size} on first use.",
    "run": "Remove background",
    "running": "Removing background…",
    "original": "Copy the original again",
    "original_done": "The original image is on the clipboard again. You can paste it.",
    "original_files": "The files you copied are on the clipboard again. You can paste them.",
    "original_partial": "Only part of the original could be copied again. If pasting doesn't work, copy it again from where you got it.",
    "original_failed": "Could not copy the original again, so the clipboard was left as it is. Try again.",
    "original_failed_partial": "Could not copy the original again, and only part of what was on the clipboard is left. Try again.",
    "original_lost": "Could not copy the original again, and the clipboard is now empty. Try again.",
    "original_changed": "The clipboard has changed, so it was left as it is.",
    "original_tip": " Until you copy something else, you can copy the original again from the right-click menu.",
    "lite": "Standard (faster)",
    "general": "High quality (slower)",
    "download_label": "{model}, download {size}",
    "quality": "Model: {model}",
    "next_download": "\nDownloads {size} on next use.",
    "quit": "Exit",
    "quit_running": "Exit (stops removing)",
    "language": "Language",
    "auto": "System language",
    "download_percent": "Downloading {model}: {percent}% ({size})",
    "download": "Downloading {model} ({size})",
    "download_failed": "Could not download the model. Check your Internet connection and try again.",
    "download_started": "Downloading the {model} model ({size}) first. Background removal starts when it finishes.",
    "bad_model": "The downloaded model is damaged. Try again.",
    "loading": "Loading model",
    "working": "Removing background",
    "busy_run": "Still removing the background. You'll get a notice when it's done.",
    "already_running": "ClipNukki is already running. Look for its icon in the taskbar tray, or under ^ at the right end of the taskbar.",
    "clipboard_error": "Could not open the clipboard. Try again.",
    "clipboard_changed": "The clipboard changed during processing. Your newer copy was kept.",
    "no_image": "No image on the clipboard. Copy an image and try again.",
    "bad_image": "Could not read this image. It may be damaged or too large. Try another image.",
    "skipped": "The image already has a transparent background, so the clipboard was left as it is.",
    "skipped_result": "The result is already on the clipboard, so it was left as it is. To run it again, first choose 'Copy the original again' from the right-click menu.",
    "done": "Background removed. You can paste the result.",
    "memory": "Out of memory. Close other apps or switch to Standard.",
    "error": "Failed: {error}",
    "settings": "Settings…",
    "set_title": "ClipNukki settings",
    "set_quality": "Model",
    "name_lite": "Standard",
    "name_general": "High quality",
    "model_line": "{name}: {speed}, {quality}, {size}, {state}",
    "speed_lite": "faster",
    "speed_general": "slower",
    "q_lite": "good results",
    "q_general": "best results",
    "mem": "Uses about {gb} GB of memory",
    "hint": "Standard is enough to start. If fine edges such as hair look rough, switch to High quality.",
    "low_mem": "This PC has {have} GB of memory, so {model} may be very slow or fail. Close other apps first.",
    "how": "How to use",
    "how1": "1. Copy an image (Ctrl+C).",
    "how2": "2. Double-click the ClipNukki icon in the taskbar tray.",
    "how2_key": "2. Double-click the ClipNukki icon in the taskbar tray, or press {keys}.",
    "hk_unset": "You can also use a shortcut (optional)  Not set",
    "hk_set": "Shortcut  {keys}",
    "hk_off": "Shortcut  {keys}  Not working now",
    "hk_choose": "Set",
    "hk_change": "Change",
    "hk_clear": "Clear",
    "hk_press": "Press the keys you want. Press Esc to cancel.",
    "hk_need": "Press it together with Ctrl, Alt, or Shift.",
    "hk_keys": "Use a letter, a number, or F1 to F24 as the last key.",
    "hk_typing": "That is used for typing. Try other keys.",
    "hk_common": "Most apps already use that. Try other keys.",
    "hk_win": "The Windows key can't be used. Try Ctrl, Alt, or Shift.",
    "hk_taken": "Another app is using it, so it can't be set. Try other keys.",
    "hk_start": "The shortcut {keys} isn't working now. You can change it in settings.",
    "how3": "3. When the \"done\" notice appears, paste (Ctrl+V).",
    "how_tip": "Can't see the icon? Look under ^ at the right end of the taskbar.",
    "s_ready": "Ready. Background removal uses the {model} model.",
    "s_missing": "The {model} model isn't downloaded yet. Download it now, or it downloads the first time you use ClipNukki.",
    "s_busy": "Downloading the {model} model: {percent}% of {size}",
    "s_fail_net": "Could not download the {model} model. Check your Internet connection and try again.",
    "s_fail_server": "The server could not provide the {model} model. Try again later. If it keeps failing, check for a new version of ClipNukki.",
    "s_fail_bad": "The file from the server isn't the {model} model this version needs. If trying again doesn't help, check for a new version of ClipNukki.",
    "s_fail_read": "Could not read the {model} model file. Another program may be using it. Try again in a moment.",
    "s_fail_other": "Could not download the {model} model: {error}",
    "b_get": "Download now ({size})",
    "b_retry": "Try again",
    "b_cancel": "Cancel",
    "b_cancelling": "Cancelling…",
    "cancelled": "The model download was cancelled.",
    "busy_download": "A model is downloading, so the background can't be removed yet. Try again when it finishes.",
    "busy_download_next": "A model is downloading. The background will be removed when it finishes.",
    "adv_show": "Show advanced settings",
    "adv_hide": "Hide advanced settings",
    "st_have": "downloaded",
    "st_missing": "not yet",
    "st_busy": "{percent}%",
    "st_failed": "failed",
    "st_unread": "can't read",
    "st_damaged": "damaged",
    "s_damaged": "The {model} model file is damaged. Download it again.",
    "s_fail_disk": "Not enough disk space for the {model} model ({size}). Free up space or choose another model folder under advanced settings.",
    "s_fail_disk_old": "Not enough disk space for the {model} model ({size}). Free up space, change the model folder, or delete the old model files (.old) this app left there if not needed.",
    "checking": "Checking the model file",
    "disk_full": "Not enough disk space to download the model ({need} needed).",
    "disk_full_old": "Not enough disk space to download the model ({need} needed). If you don't need them, you can delete the old model files (.old) this app left in the model folder.",
    "move_disk": "Not enough space in the new folder ({need} needed).",
    "clip_partial": "Background removed, but only some clipboard formats could be written. Some apps may paste it without transparency.",
    "clip_restored": "Could not put the result on the clipboard, so what you copied was put back. Try again.",
    "clip_partial_restore": "Could not put the result on the clipboard, and only part of what you copied could be put back. If pasting doesn't work, copy it again.",
    "clip_other_formats": " Other formats copied with it were not put back.",
    "clip_lost": "Could not put the result on the clipboard, and what you copied could not be put back. Copy it again.",
    "save_fail": "Could not save the setting, so the previous value is kept.\n{error}",
    "save_fail_short": "Could not save the setting: {error}",
    "err_access": "no permission, or another program is using the file",
    "err_disk": "not enough disk space",
    "set_location": "Model folder",
    "set_change": "Change…",
    "set_open": "Open",
    "set_pick": "Choose a folder for the models",
    "set_bad_folder": "Could not write to that folder. Choose another one.",
    "set_move_note": "Models you already downloaded are moved from\n{old}\nto the new folder, so nothing is downloaded again. Moving can take a minute.\n\nChange the folder?",
    "set_moving": "Moving models…",
    "set_move_fail": "Could not move the models: {error}\nThe folder was not changed.",
    "n_model": "Saved. Applies from the next background removal.",
    "n_language": "Saved. Applied now.",
    "n_folder": "Saved. The new folder is used from now on.",
    "n_auto": "Saved. Applies from the next Windows start.",
    "set_reset_note": "Move your models back to the default folder?\n{old}\nNothing is downloaded again.",
    "set_busy_folder": "Wait for the download to finish before changing the folder.",
    "set_default": "Default",
    "set_autostart": "Start ClipNukki when Windows starts",
    "set_autostart_fail": "Could not change the startup setting: {error}",
    "set_trim": "Crop empty space",
    "trim_note": "Cuts off the empty space left after the background is removed, so the image gets smaller.",
    "set_language": "Language",
    "set_close": "Close",
    "set_busy_dl": "A download is already running.",
    "set_dl_done": "{model} model downloaded.",
}
KO = {
    "title": "클립보드 누끼",
    "tip": "클립보드 누끼: 더블클릭해 누끼 따기",
    "welcome": "이미지를 복사하고 이 아이콘을 더블클릭하세요.\n처음 쓸 때 {model} 모델({size})을 내려받습니다.",
    "run": "누끼 따기",
    "running": "누끼 따는 중…",
    "original": "원본 다시 복사",
    "original_done": "원본 그림을 다시 복사했습니다. 원하는 곳에 붙여넣으면 됩니다.",
    "original_files": "복사했던 파일을 다시 복사했습니다. 원하는 곳에 붙여넣으면 됩니다.",
    "original_partial": "원본의 일부 형식만 다시 복사했습니다. 붙여넣기가 안 되면 처음 복사한 곳에서 다시 복사해 주세요.",
    "original_failed": "원본을 다시 복사하지 못해 클립보드를 그대로 두었습니다. 다시 시도해 주세요.",
    "original_failed_partial": "원본을 다시 복사하지 못했고, 클립보드 내용도 일부 형식만 남았습니다. 다시 시도해 주세요.",
    "original_lost": "원본을 다시 복사하지 못했고 클립보드가 비었습니다. 다시 시도해 주세요.",
    "original_changed": "클립보드가 바뀌어 지금 내용을 그대로 두었습니다.",
    "original_tip": " 다른 것을 복사하기 전까지 아이콘을 오른쪽 클릭해 원본을 다시 복사할 수 있습니다.",
    "lite": "기본 (빠름)",
    "general": "고품질 (느림)",
    "download_label": "{model} 모델 내려받기 ({size})",
    "quality": "모델: {model}",
    "next_download": "\n다음에 누끼를 딸 때 모델({size})을 내려받습니다.",
    "quit": "종료",
    "quit_running": "종료 (누끼 따기 중단)",
    "language": "언어",
    "auto": "시스템 언어",
    "download_percent": "{model} 모델 내려받는 중 {percent}% ({size})",
    "download": "{model} 모델 내려받는 중 ({size})",
    "download_failed": "모델을 내려받지 못했습니다. 인터넷 연결을 확인하고 다시 실행해 주세요.",
    "download_started": "{model} 모델({size})을 먼저 내려받습니다. 끝나면 이어서 누끼를 땁니다.",
    "bad_model": "내려받은 모델이 손상됐습니다. 다시 시도해 주세요.",
    "loading": "모델 불러오는 중…",
    "working": "누끼 따는 중…",
    "busy_run": "아직 누끼를 따는 중입니다. 끝나면 알려 드립니다.",
    "already_running": "클립보드 누끼가 이미 실행 중입니다. 작업 표시줄 오른쪽이나 ^를 눌러 나오는 곳에서 아이콘을 찾아 주세요.",
    "clipboard_error": "클립보드를 열 수 없습니다. 다시 시도해 주세요.",
    "clipboard_changed": "처리 중에 클립보드가 바뀌어 새로 복사한 내용을 그대로 두었습니다.",
    "no_image": "클립보드에 이미지가 없습니다. 이미지를 복사한 뒤 다시 실행해 주세요.",
    "bad_image": "이미지를 읽을 수 없습니다. 파일이 손상됐거나 너무 클 수 있습니다. 다른 이미지로 다시 시도해 주세요.",
    "skipped": "이미 배경이 투명해서 클립보드를 그대로 두었습니다.",
    "skipped_result": "클립보드에 이미 배경을 지운 결과가 있어 그대로 두었습니다. 다시 지우려면 아이콘을 오른쪽 클릭해 '원본 다시 복사'를 누른 뒤 실행해 주세요.",
    "done": "누끼 완료. 원하는 곳에 붙여넣으면 됩니다.",
    "memory": "메모리가 부족합니다. 다른 프로그램을 닫거나 기본 모델로 바꿔 보세요.",
    "error": "실패: {error}",
    "settings": "설정…",
    "set_title": "클립보드 누끼 설정",
    "set_quality": "모델",
    "name_lite": "기본",
    "name_general": "고품질",
    "model_line": "{name}: {speed}, {quality}, {size}, {state}",
    "speed_lite": "빠름",
    "speed_general": "느림",
    "q_lite": "보통 품질",
    "q_general": "최고 품질",
    "mem": "필요한 메모리 약 {gb}GB",
    "hint": "보통은 기본 모델로 충분합니다.\n머리카락처럼 가는 경계가 잘 안 나오면 고품질 모델로 바꿔 보세요.",
    "low_mem": "이 PC의 메모리는 {have}GB라 {model} 모델을 쓰면 매우 느리거나 실패할 수 있습니다. 다른 프로그램을 닫고 사용해 주세요.",
    "how": "쓰는 법",
    "how1": "1. 이미지를 복사하세요 (Ctrl+C).",
    "how2": "2. 작업 표시줄 오른쪽의 클립보드 누끼 아이콘을 더블클릭하세요.",
    "how2_key": "2. 작업 표시줄 오른쪽의 클립보드 누끼 아이콘을 더블클릭하거나 {keys}{particle} 누르세요.",
    "hk_unset": "단축키로도 할 수 있습니다(선택 사항)  정하지 않음",
    "hk_set": "단축키  {keys}",
    "hk_off": "단축키  {keys}  지금 동작하지 않음",
    "hk_choose": "정하기",
    "hk_change": "바꾸기",
    "hk_clear": "지우기",
    "hk_press": "원하는 키를 누르세요. Esc를 누르면 취소됩니다",
    "hk_need": "Ctrl, Alt, Shift 중 하나와 함께 다른 키를 눌러 주세요",
    "hk_keys": "마지막 키는 글자, 숫자, F1~F24 중 하나로 정해 주세요",
    "hk_typing": "글을 입력할 때 쓰는 키와 겹쳐 정할 수 없습니다. 다른 키를 눌러 보세요",
    "hk_common": "널리 쓰이는 단축키와 겹쳐 정할 수 없습니다. 다른 키를 눌러 보세요",
    "hk_win": "Windows 키는 쓸 수 없습니다. Ctrl, Alt, Shift 중 하나와 함께 눌러 보세요",
    "hk_taken": "다른 프로그램이 사용 중이라 정할 수 없습니다. 다른 키를 눌러 보세요",
    "hk_start": "{keys} 단축키가 지금 동작하지 않습니다. 설정에서 다른 키로 바꿀 수 있습니다.",
    "how3": "3. \"누끼 완료\" 알림이 뜨면 붙여넣으세요 (Ctrl+V).",
    "how_tip": "아이콘이 안 보이면 작업 표시줄 오른쪽의 ^를 눌러 아이콘이 있는지 확인해 주세요.",
    "s_ready": "준비됐습니다. {model} 모델로 바로 누끼를 딸 수 있습니다.",
    "s_missing": "{model} 모델을 아직 내려받지 않았습니다. 지금 받거나, 처음 누끼를 딸 때 자동으로 내려받습니다.",
    "s_busy": "{model} 모델을 내려받는 중입니다: {percent}% ({size})",
    "s_fail_net": "{model} 모델을 내려받지 못했습니다. 인터넷 연결을 확인하고 다시 내려받아 주세요.",
    "s_fail_server": "서버에서 {model} 모델을 내려받을 수 없습니다. 잠시 뒤 다시 시도해 보고, 계속 안 되면 ClipNukki 새 버전이 있는지 확인해 주세요.",
    "s_fail_bad": "서버에서 받은 파일이 이 버전용 {model} 모델과 맞지 않습니다. 다시 내려받아도 안 되면 ClipNukki 새 버전이 있는지 확인해 주세요.",
    "s_fail_read": "{model} 모델 파일을 읽을 수 없습니다. 다른 프로그램이 사용 중일 수 있으니 잠시 뒤 다시 시도해 주세요.",
    "s_fail_other": "{model} 모델을 내려받지 못했습니다: {error}",
    "b_get": "지금 내려받기 ({size})",
    "b_retry": "다시 내려받기",
    "b_cancel": "취소",
    "b_cancelling": "취소하는 중…",
    "cancelled": "모델 내려받기를 취소했습니다.",
    "busy_download": "모델을 내려받는 중이라 아직 누끼를 딸 수 없습니다. 끝나면 다시 실행해 주세요.",
    "busy_download_next": "모델을 내려받는 중입니다. 끝나면 누끼를 이어서 땁니다.",
    "adv_show": "고급 설정 보기",
    "adv_hide": "고급 설정 숨기기",
    "st_have": "내려받아 둠",
    "st_missing": "내려받지 않음",
    "st_busy": "{percent}%",
    "st_failed": "내려받지 못함",
    "st_unread": "읽지 못함",
    "st_damaged": "손상됨",
    "s_damaged": "{model} 모델 파일이 손상됐습니다. 다시 내려받아 주세요.",
    "s_fail_disk": "디스크 공간이 부족해 {model} 모델({size})을 내려받지 못했습니다. 공간을 비우거나 고급 설정에서 다른 저장 위치를 골라 주세요.",
    "s_fail_disk_old": "디스크 공간이 부족해 {model} 모델({size})을 내려받지 못했습니다. 공간을 비우거나 저장 위치를 바꿔 주세요. 모델 저장 폴더에 ClipNukki가 남긴 옛 모델 파일(.old)은 필요 없으면 삭제해 주세요.",
    "checking": "모델 파일 확인 중…",
    "disk_full": "디스크 공간이 부족해 모델을 내려받지 못했습니다 ({need} 필요).",
    "disk_full_old": "디스크 공간이 부족해 모델을 내려받지 못했습니다 ({need} 필요). 모델 저장 폴더에 ClipNukki가 남긴 옛 모델 파일(.old)은 필요 없으면 삭제해 주세요.",
    "move_disk": "새 폴더의 공간이 부족합니다 ({need} 필요).",
    "clip_partial": "누끼는 땄지만 결과의 일부 형식만 클립보드에 넣었습니다. 붙여넣는 프로그램에 따라 투명 배경이 유지되지 않을 수 있습니다.",
    "clip_restored": "결과를 클립보드에 넣지 못해, 복사했던 내용을 되돌려 놓았습니다. 다시 시도해 주세요.",
    "clip_partial_restore": "결과를 클립보드에 넣지 못했고, 복사했던 내용도 일부 형식만 되돌렸습니다. 붙여넣기가 안 되면 다시 복사해 주세요.",
    "clip_other_formats": " 함께 복사된 다른 형식은 되돌리지 못했습니다.",
    "clip_lost": "결과를 클립보드에 넣지 못했고 복사했던 내용도 되돌리지 못했습니다. 다시 복사해 주세요.",
    "save_fail": "설정을 저장하지 못해 이전 값을 그대로 씁니다.\n{error}",
    "save_fail_short": "설정을 저장하지 못했습니다: {error}",
    "err_access": "권한 없음 또는 다른 프로그램이 파일 사용 중",
    "err_disk": "디스크 공간 부족",
    "set_location": "모델 저장 위치",
    "set_change": "바꾸기…",
    "set_open": "폴더 열기",
    "set_pick": "모델을 저장할 폴더를 골라 주세요",
    "set_bad_folder": "이 폴더에는 저장할 수 없습니다. 다른 폴더를 골라 주세요.",
    "set_move_note": "이미 내려받은 모델을 새 폴더로 옮깁니다. 다시 내려받지 않습니다. 옮기는 데 1분쯤 걸릴 수 있습니다.\n현재 폴더: {old}\n\n폴더를 바꿀까요?",
    "set_moving": "모델을 옮기는 중…",
    "set_move_fail": "모델을 옮기지 못했습니다: {error}\n폴더는 바뀌지 않았습니다.",
    "n_model": "저장했습니다. 다음에 누끼를 딸 때부터 적용됩니다.",
    "n_language": "저장했습니다. 바로 적용됩니다.",
    "n_folder": "저장했습니다. 지금부터 새 폴더를 씁니다.",
    "n_auto": "저장했습니다. 다음에 Windows를 시작할 때부터 적용됩니다.",
    "set_reset_note": "모델을 기본 저장 폴더로 옮길까요?\n현재 폴더: {old}\n다시 내려받지 않습니다.",
    "set_busy_folder": "내려받기가 끝난 뒤에 폴더를 바꿀 수 있습니다.",
    "set_default": "기본값",
    "set_autostart": "Windows를 켤 때 함께 시작",
    "set_autostart_fail": "자동 시작 설정을 바꾸지 못했습니다: {error}",
    "set_trim": "빈 여백 잘라내기",
    "trim_note": "배경을 지운 뒤 남은 빈 여백을 잘라내어 이미지 크기를 줄입니다.",
    "set_language": "언어",
    "set_close": "닫기",
    "set_busy_dl": "이미 모델을 내려받는 중입니다.",
    "set_dl_done": "{model} 모델을 내려받았습니다.",
}

os.makedirs(PERSONAL_DIR or DATA, exist_ok=True)
_session = None
_session_key = None
_session_lock = threading.Lock()
_busy = threading.Lock()
_job = "busy_run"  # _busy를 잡은 일의 안내 문구 키. 잡은 쪽이 바로 적는다
_unload_timer = None
_download_lock = threading.Lock()
_downloading = {}
_download_error = {}  # key -> (kind, detail), 마지막 내려받기가 실패했을 때만
_cancel = threading.Event()  # 지금 받는 것을 그만두라는 표시. 받기가 들어 있는 일을 새로 시작할 때 지운다
_moving = threading.Event()
_config_lock = threading.Lock()


def log(msg):
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass  # 기록을 못 남긴다고 하던 일(모델 되돌리기 등)을 멈추지 않는다


def hotkey_problem(mods, vk):
    """단축키로 받지 않는 까닭의 문구 키. 받아도 되면 None."""
    if not mods:
        return "hk_need"
    if vk not in HOTKEY_KEYS:
        return "hk_keys"
    if mods == 4 and vk < win32con.VK_F1:
        return "hk_typing"
    return "hk_common" if mods << 8 | vk in COMMON_HOTKEYS else None


def types_text(mods, vk):
    """Ctrl+Alt(AltGr)로 글자를 쓰는 자판에서 이 짝이 글자를 내는지. 지금 자판만 본다."""
    if mods & 3 != 3:
        return False
    state, text = (ctypes.c_ubyte * 256)(), ctypes.create_unicode_buffer(8)
    for bit, key, _ in HOTKEY_MODS:
        state[key] = 0x80 if mods & bit else 0
    return windll.user32.ToUnicode(vk, 0, state, text, 8, 4) != 0 and text[0] >= " "  # 4: 자판 상태를 바꾸지 않는다


def hotkey_text(value):
    return "+".join([name for bit, _, name in HOTKEY_MODS if value >> 8 & bit] + [HOTKEY_KEYS[value & 0xFF]])


def load_config():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            cfg = json.load(f)
    except (OSError, ValueError):
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    model = cfg.get("model")
    if not isinstance(model, str) or model not in MODELS:
        cfg["model"] = "general" if PERSONAL_DIR else "lite"
    if cfg.get("language") not in ("auto", "en", "ko"):
        cfg["language"] = "ko" if PERSONAL_DIR else "auto"
    if not isinstance(cfg.get("model_dir"), str) or not cfg["model_dir"].strip():
        cfg.pop("model_dir", None)
    hotkey = cfg.get("hotkey")
    if type(hotkey) is not int or not 0 < hotkey < 8 << 8 or hotkey_problem(hotkey >> 8, hotkey & 0xFF):
        cfg.pop("hotkey", None)
    if cfg.get("trim") is not True:
        cfg.pop("trim", None)
    if cfg.get("original_tip") is not True:
        cfg.pop("original_tip", None)
    return cfg


def save_config(cfg):
    tmp = CONFIG + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        os.replace(tmp, CONFIG)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def update_config(**changes):
    """디스크에 먼저 저장하고, 저장된 뒤에만 실행 중인 설정을 바꾼다(실패하면 OSError, 화면과 파일 모두 이전 값)."""
    with _config_lock:  # 폴더를 옮기는 스레드와 설정 창이 동시에 저장해도 서로의 값을 지우지 않게
        new = dict(config)
        for k, v in changes.items():
            if v is None:
                new.pop(k, None)
            else:
                new[k] = v
        save_config(new)
        config.update(new)  # 다른 스레드가 읽는 중이라 비우지 않고 바뀐 값만 덮는다
        for k in config.keys() - new.keys():
            del config[k]


config = load_config()


def tr(key, **values):
    language = config["language"]
    if language == "auto":
        language = "ko" if (windll.kernel32.GetUserDefaultUILanguage() & 0x3FF) == 0x12 else "en"
    return (KO if language == "ko" else EN)[key].format(**values)


def models_dir():
    return config.get("model_dir") or DEFAULT_MODELS_DIR


def model_size(key):
    return f"{MODELS[key]['bytes'] / (1024 ** 2):.0f} MiB"


def model_path(key):
    model = MODELS[key]
    if PERSONAL_DIR:
        xdg = os.environ.get("XDG_DATA_HOME")
        legacy_home = os.environ.get("U2NET_HOME") or os.path.join(xdg or "~", ".u2net")
        default_home = os.path.join(xdg, "rembg") if xdg else os.path.join("~", ".rembg")
        rembg_home = os.environ.get("U2NET_HOME") or os.environ.get("REMBG_HOME", default_home)
        model_name = os.path.splitext(model["file"])[0]
        for directory in (os.path.join(rembg_home, "models", model_name), legacy_home):
            cached = os.path.join(os.path.expanduser(directory), model["file"])
            if os.path.isfile(cached) and quick_check(key, cached) in ("ok", "unknown", "unread"):
                return cached
    return os.path.join(models_dir(), model["file"])


def md5_of(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def open_url(req):
    # 갓 설치한 윈도우는 루트 인증서를 처음 쓸 때 받아 오는데, 파이썬은 그 과정을 거치지 않아
    # 인증서 확인에 실패한다(Sandbox 시험 2026-11-27). 그럴 때만 certifi 인증서 묶음으로 다시 연다.
    import ssl
    try:
        return urllib.request.urlopen(req, timeout=60)
    except urllib.error.URLError as e:
        if not isinstance(e.reason, ssl.SSLCertVerificationError):
            raise
    import certifi
    ctx = ssl.create_default_context(cafile=certifi.where())
    return urllib.request.urlopen(req, timeout=60, context=ctx)


class DownloadError(RuntimeError):
    def __init__(self, message, kind):
        super().__init__(message)
        self.kind = kind


class DownloadCancelled(Exception):
    pass


def stop_if_cancelled():
    if _cancel.is_set():
        raise DownloadCancelled


def unread_error(key):
    return DownloadError(tr("s_fail_read", model=tr("name_" + key)), "read")


# 모델 검사 기록. 해시(md5)는 처음 한 번만 계산하고, 그때의 크기와 수정 시각을 적어 둔다.
# 다음부터는 크기와 수정 시각이 같으면 해시를 다시 계산하지 않는다(파일이 바뀌면 다시 검사).
_verified = None
_verified_lock = threading.Lock()


def _verified_db():
    global _verified
    if _verified is None:
        try:
            with open(VERIFIED, encoding="utf-8") as f:
                data = json.load(f)
            # 망가진 값은 버린다. 그 파일은 다음에 쓸 때 다시 검사해 새로 적는다.
            _verified = {k: v for k, v in data.items() if isinstance(v, dict) and isinstance(v.get("ok"), bool)}
        except (OSError, ValueError, AttributeError):
            _verified = {}
    return _verified


def _stat_key(path):
    st = os.stat(path)
    return [st.st_size, st.st_mtime_ns]


def _save_verified():
    tmp = VERIFIED + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_verified, f)
        os.replace(tmp, VERIFIED)
    except OSError as e:
        log(f"could not save model check record: {e!r}")  # 기록을 못 남기면 다음에 한 번 더 검사할 뿐이다


def record_model(path, ok):
    with _verified_lock:
        try:
            _verified_db()[os.path.normcase(path)] = {"stat": _stat_key(path), "ok": ok}
        except OSError:
            return
        _save_verified()


def forget_model(path):
    with _verified_lock:
        if _verified_db().pop(os.path.normcase(path), None) is not None:
            _save_verified()


def quick_check(key, path, read=True):
    """'ok' 검사한 정상 파일, 'unknown' 크기는 맞지만 아직 해시를 안 본 파일, 'bad' 내용이 다름, 'unread' 못 읽음, 'missing' 없음.

    해시는 계산하지 않는다. 첫 1바이트만 읽어 보므로 뒤쪽만 못 읽는 파일은 가려내지 못한다.
    read가 False면 파일을 열지 않고 크기와 시각만 본다."""
    try:
        stat = _stat_key(path)
        if stat[0] != MODELS[key]["bytes"]:
            return "bad"
        if read:
            with open(path, "rb") as f:
                f.read(1)
    except (FileNotFoundError, NotADirectoryError):
        return "missing"
    except OSError:
        return "unread"
    with _verified_lock:
        rec = _verified_db().get(os.path.normcase(path))
    if rec and rec.get("stat") == stat:
        return "ok" if rec.get("ok") else "bad"
    return "unknown"


def verify_model(key, path):
    """해시로 확인하고 결과를 기록한다(느림: 내려받기 직전, 처음 쓸 때, 옮길 때만). 못 읽으면 손상으로 보지 않고 None."""
    try:
        ok = md5_of(path) == MODELS[key]["md5"]
    except OSError as e:
        log(f"could not read model {path}: {e!r}")
        return None
    record_model(path, ok)
    if not ok:
        log(f"model damaged: {path}")
    return ok


def check_model(key, path):
    st = quick_check(key, path)
    if st == "unknown":
        st = {True: "ok", False: "bad", None: "unread"}[verify_model(key, path)]
    return st


def own_model_path(key):
    return os.path.join(models_dir(), MODELS[key]["file"])


def set_aside(path):
    """내용이 다른 파일을 지우지 않고 옆에 다른 이름(.1.old, .2.old ...)으로 남기고 그 경로를 돌려준다. 실패하면 OSError.

    앱이 받은 파일인지 사용자가 둔 다른 모델인지 확실히 가릴 수 없어서 어느 쪽이든 지우지 않는다."""
    n = 1
    while os.path.lexists(f"{path}.{n}.old"):
        n += 1
    aside = f"{path}.{n}.old"
    os.replace(path, aside)
    forget_model(path)
    log(f"kept a different file as {aside}")
    return aside


def disk_text(name):
    """디스크 부족 안내의 문구 키. 앱이 남긴 .old 파일이 모델 폴더에 있으면 지워도 된다는 말이 든 것을 고른다."""
    try:
        names = os.listdir(models_dir())
    except OSError:
        return name
    # 숫자는 set_aside, 8글자는 clean_leftovers가 붙인 이름이다
    kept = "|".join(re.escape(m["file"]) for m in MODELS.values())
    return name + "_old" if any(re.fullmatch(rf"({kept})\.(\d+|[a-z0-9_]{{8}})\.old", n) for n in names) else name


def clean_leftovers():
    """받거나 옮기다 꺼져서 남은 임시 파일을 치운다(앱이 만든 이름만, 지금 모델 폴더에서만).

    쓰는 중인 임시 파일을 지우지 않게 _download_lock을 잡고 부른다."""
    folder = models_dir()
    try:
        names = os.listdir(folder)
    except OSError:
        return
    for key, m in MODELS.items():
        dest = os.path.join(folder, m["file"])
        for name in names:
            # 가운데 8글자는 tempfile이 붙인 것이다. .part.old는 옛 판이 폴더를 옮길 때 잠시 이름을 바꿔 둔 원래 파일이다.
            found = re.fullmatch(re.escape(m["file"]) + r"\.[a-z0-9_]{8}\.part(\.old)?", name)
            path = os.path.join(folder, name)
            if not found or not os.path.isfile(path):
                continue
            try:
                if found[1] and md5_of(path) != m["md5"]:  # 원래 있던 다른 파일이다. 지우지 않고 이름만 정리한다
                    os.replace(path, path[:-len(".part.old")] + ".old")
                    continue
                if found[1]:
                    st = check_model(key, dest)
                    if st == "unread":
                        continue
                    if st != "ok":  # 하나 남은 정상 모델이라 제자리로 되돌린다
                        if st == "bad":
                            set_aside(dest)
                        os.replace(path, dest)
                        record_model(dest, True)
                        log(f"restored model {dest}")
                        continue
                os.remove(path)
                log(f"removed leftover {path}")
            except OSError as e:
                log(f"could not clean {path}: {e!r}")


def short_error(e):
    """화면에 보일 짧은 이유. 자세한 내용은 로그에 남긴다."""
    if isinstance(e, PermissionError) or getattr(e, "winerror", None) in (5, 32, 33):
        return tr("err_access")
    if disk_error(e):
        return tr("err_disk")
    if isinstance(e, OSError) and e.strerror:
        return e.strerror
    return str(e)


def disk_error(e):
    return getattr(e, "errno", None) == 28 or getattr(e, "winerror", None) in (39, 112)


def download_model(key, progress):
    m = MODELS[key]
    with _download_lock:
        dest = model_path(key)
        st = quick_check(key, dest)
        if st == "unknown":
            progress(tr("checking"))
            st = check_model(key, dest)
        if st == "bad" and dest != own_model_path(key):
            dest = own_model_path(key)  # 다른 곳의 파일(개인판 rembg 캐시)은 건드리지 않고 이 앱의 폴더를 쓴다
            st = check_model(key, dest)
        _download_error.pop(key, None)
        if st == "ok":
            return dest
        if st == "unread":
            raise unread_error(key)
        if st == "bad":
            try:
                set_aside(dest)
            except OSError as e:
                _download_error[key] = ("read", "")
                raise unread_error(key) from e
        _downloading[key] = 0
        try:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            free = shutil.disk_usage(os.path.dirname(dest)).free
            if free < m["bytes"] + DISK_MARGIN:
                raise DownloadError(tr(disk_text("disk_full"), need=model_size(key)), "disk")
            return _download(key, m, dest, progress)
        except Exception as e:
            if isinstance(e, DownloadCancelled) or _cancel.is_set():  # 취소를 누른 뒤에는 어떤 오류로 끝나도 취소다
                log(f"download cancelled: {m['file']} ({e!r})")
                raise DownloadCancelled from e
            _download_error[key] = (e.kind, "") if isinstance(e, DownloadError) else ("other", str(e))
            raise
        finally:
            _downloading.pop(key, None)


def _download(key, m, dest, progress):
    tmp = None
    req = urllib.request.Request(m["url"], headers={"User-Agent": "ClipNukki"})
    size = model_size(key)
    progress(tr("download", model=tr(key), size=size))
    try:
        stop_if_cancelled()
        try:
            with open_url(req) as r, tempfile.NamedTemporaryFile(
                dir=os.path.dirname(dest), prefix=m["file"] + ".", suffix=".part", delete=False
            ) as f:
                tmp = f.name
                _cancel.response = r  # 연결이 멈추면 read가 안 돌아와, 취소가 소켓을 닫는다
                if r.length not in (None, m["bytes"]):  # 서버의 파일이 바뀌었다. 끝까지 받을 필요가 없다
                    log(f"unexpected file on server: {r.length} bytes")
                    raise DownloadError(tr("s_fail_bad", model=tr("name_" + key)), "bad")
                done, last = 0, 0
                for chunk in iter(lambda: r.read(1 << 16), b""):  # 느린 연결에서도 취소를 곧 알아챈다
                    stop_if_cancelled()
                    f.write(chunk)
                    done += len(chunk)
                    _downloading[key] = min(done * 100 // m["bytes"], 100)
                    now = time.monotonic()
                    if now - last > 1:
                        last = now
                        progress(tr("download_percent", model=tr(key), size=size, percent=_downloading[key]))
        except urllib.error.HTTPError as e:
            log(f"download failed: {e!r}")
            raise DownloadError(tr("s_fail_server", model=tr("name_" + key)), "server") from e
        except OSError as e:
            log(f"download failed: {e!r}")
            if disk_error(e):
                raise DownloadError(tr(disk_text("disk_full"), need=size), "disk") from e
            raise DownloadError(tr("download_failed"), "net") from e
        if done != m["bytes"]:  # 연결이 끊겨 덜 받은 경우. 손상이 아니라 네트워크 문제로 안내한다
            log(f"download incomplete: {done} of {m['bytes']} bytes")
            raise DownloadError(tr("download_failed"), "net")
        if md5_of(tmp) != m["md5"]:
            raise DownloadError(tr("s_fail_bad", model=tr("name_" + key)), "bad")
        stop_if_cancelled()  # 큰 파일은 해시를 재는 데 몇 초 걸린다
        if os.path.lexists(dest):  # 받는 사이에 생긴 파일도 덮지 않는다
            set_aside(dest)
        os.replace(tmp, dest)
        record_model(dest, True)
    finally:
        if tmp and os.path.exists(tmp):
            os.remove(tmp)
    log(f"downloaded {m['file']}")
    return dest


class MoveError(RuntimeError):
    pass


def move_models(old, new):
    """모델 폴더 바꾸기 1단계: 정상인 모델만 새 폴더에 복사한다. 옛 파일은 아직 지우지 않는다.

    하나라도 실패하면 이번에 복사한 파일을 지우고 MoveError를 낸다(옛 폴더와 설정은 그대로라 다시 받을 필요가 없다).
    새 폴더에 이미 정상 파일이 있으면 복사하지 않고 그대로 쓴다(지난번에 중간까지 옮긴 경우 이어서 끝냄).
    돌려주는 plan으로 설정 저장 뒤 finish_move(옛 파일 정리) 또는 undo_move(되돌리기)를 부른다.
    """
    os.makedirs(new, exist_ok=True)
    plan = []
    if same_place(old, new):
        # 정션, 심볼릭 링크, 짧은 이름, 상대 경로처럼 글자는 달라도 같은 폴더면 옮길 것이 없다(옛 파일을 지우면 모델이 사라진다)
        log(f"same folder, nothing to move: {old} = {new}")
        return plan
    for key, m in MODELS.items():
        src, dst = os.path.join(old, m["file"]), os.path.join(new, m["file"])
        if not os.path.isfile(src) or same_place(src, dst):
            continue
        src_state, dst_state = check_model(key, src), check_model(key, dst)
        if src_state == "bad":
            log(f"not moving damaged model {src}")
            continue
        if "unread" in (src_state, dst_state):
            raise MoveError(tr("s_fail_read", model=tr("name_" + key)))
        plan.append((key, src, dst, dst_state != "ok", None))
    need = sum(MODELS[k]["bytes"] for k, _, _, copy, _ in plan if copy)
    if need and shutil.disk_usage(new).free < need + DISK_MARGIN:
        raise MoveError(tr("move_disk", need=f"{need / 2 ** 20:.0f} MiB"))
    done = []
    try:
        for i, (key, src, dst, copy, _) in enumerate(plan):
            if not copy:
                continue
            fd, tmp = tempfile.mkstemp(dir=new, prefix=MODELS[key]["file"] + ".", suffix=".part")
            os.close(fd)
            backup = None
            try:
                shutil.copyfile(src, tmp)
                if md5_of(tmp) != MODELS[key]["md5"]:
                    raise OSError("copied file does not match the model")
                if os.path.lexists(dst):
                    backup = set_aside(dst)
                os.replace(tmp, dst)
            except OSError:
                if backup:
                    os.replace(backup, dst)
                raise
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
            plan[i] = (key, src, dst, copy, backup)
            done.append(plan[i])
            record_model(dst, True)
    except OSError as e:
        log(f"move failed, rolling back: {e!r}")
        undo_move(done)
        raise MoveError(tr("move_disk", need=model_size(key)) if disk_error(e) else short_error(e)) from e
    return plan


def undo_move(plan):
    for key, src, dst, copy, backup in plan:
        if copy and (backup or os.path.exists(dst)):
            forget_model(dst)
            try:
                if backup:
                    os.replace(backup, dst)
                else:
                    os.remove(dst)
            except OSError as e:
                log(f"could not undo copy {dst}: {e!r}")


def same_place(a, b):
    """두 경로가 실제로 같은 파일이나 폴더인지(볼륨과 파일 ID로 비교). 한쪽이 없으면 글자로만 비교한다."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def finish_move(plan):
    for key, src, dst, copy, backup in plan:
        # 새 위치에 따로 있는 정상 파일(지우기 직전에 해시 확인)이 있을 때만 옛 파일을 지운다
        if same_place(src, dst) or not verify_model(key, dst):
            log(f"kept {src}: new copy missing, damaged or same file")
            continue
        forget_model(src)
        try:
            os.remove(src)
            log(f"moved {MODELS[key]['file']} to {os.path.dirname(dst)}")
        except OSError as e:
            log(f"copied but could not delete old model {src}: {e!r}")


def model_status(key, read=True):
    """('have'|'busy'|'failed'|'unread'|'damaged'|'missing', percent). 해시는 계산하지 않는다."""
    if key in _downloading:
        return "busy", _downloading[key]
    st = quick_check(key, model_path(key), read)
    if st == "unread":
        return "unread", 0
    if st != "bad" and _download_error.get(key, ("",))[0] == "read":  # 옆으로 못 치운 파일이 없어졌거나 정상이 됐다
        _download_error.pop(key, None)
    if st in ("ok", "unknown"):
        return "have", 100
    if key in _download_error:
        return "failed", 0
    return ("damaged" if st == "bad" else "missing"), 0


def total_memory_gb():
    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
    st = MEMORYSTATUSEX()
    st.dwLength = ctypes.sizeof(st)
    if not windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
        return 0
    return round(st.ullTotalPhys / 2 ** 30)


def out_of_memory(e):
    """onnxruntime은 메모리를 못 잡아도 MemoryError가 아니라 자체 예외를 낸다. 종류로는 다른 오류와 가를 수 없어 문구로 가른다."""
    # onnxruntime 판이 바뀌어 문구가 달라지거나 목록에 없는 문구면 메모리 부족이 아니라 일반 오류로 나온다.
    if isinstance(e, MemoryError):
        return True
    text = str(e).lower()
    return type(e).__module__.startswith("onnxruntime") and any(
        phrase in text for phrase in ("bad allocation", "bad_alloc", "failed to allocate memory"))


def get_session(progress):
    global _session, _session_key
    key = config["model"]
    with _session_lock:
        if _session is None or _session_key != key:
            _session = None
            path = download_model(key, progress)
            progress(tr("loading"))
            import onnxruntime as ort
            try:
                ort.disable_telemetry_events()  # 공식 빌드는 사용 정보 수집이 기본으로 켜져 있다
            except Exception as e:
                log(f"could not turn off onnxruntime telemetry: {e!r}")
            opts = ort.SessionOptions()
            opts.enable_cpu_mem_arena = False
            opts.enable_mem_pattern = False
            t = time.time()
            try:
                _session = ort.InferenceSession(path, sess_options=opts, providers=["CPUExecutionProvider"])
            except Exception as e:
                if out_of_memory(e):
                    raise
                # 검사 기록 뒤에 파일이 망가졌을 수 있다. 해시로 다시 보고 내용이 다르면 다음에 새로 받게 한다.
                ok = verify_model(key, path)
                if ok is None:
                    raise unread_error(key) from e
                if not ok:
                    raise DownloadError(tr("bad_model"), "bad") from e
                raise
            _session_key = key
            log(f"model {key} ready in {time.time() - t:.1f}s")
        return _session


def unload_session():
    global _session, _session_key
    with _session_lock:
        if _session is None:
            return
        _session = None
        _session_key = None
    import gc
    gc.collect()
    log("model unloaded (idle)")


def cancel_unload():
    if _unload_timer is not None:
        _unload_timer.cancel()


def schedule_unload():
    global _unload_timer
    cancel_unload()
    _unload_timer = threading.Timer(IDLE_UNLOAD, unload_session)
    _unload_timer.daemon = True
    _unload_timer.start()


def predict_mask(sess, img):
    import numpy as np
    if img.mode == "RGBA":
        arr = np.asarray(img)
        opaque = arr[..., 3] > 128
        mean = arr[opaque][:, :3].mean(0) if opaque.any() else (128, 128, 128)
        flat = Image.new("RGB", img.size, tuple(int(255 - c) for c in mean))
        flat.paste(img, mask=img.split()[3])
    else:
        flat = img.convert("RGB")
    im = flat.resize((1024, 1024), Image.Resampling.LANCZOS)
    a = np.asarray(im, dtype=np.float64)
    a = a / max(a.max(), 1e-6)
    a = (a - (0.485, 0.456, 0.406)) / (0.229, 0.224, 0.225)
    x = a.transpose(2, 0, 1)[None].astype(np.float32)
    out = sess.run(None, {sess.get_inputs()[0].name: x})[0][:, 0]
    pred = 1 / (1 + np.exp(-out))
    pred = (pred - pred.min()) / max(pred.max() - pred.min(), 1e-6)
    mask = Image.fromarray((np.squeeze(pred) * 255).astype("uint8"), mode="L")
    return mask.resize(img.size, Image.Resampling.LANCZOS)


def gray_to_8bit(img):
    """16비트 회색조, 32비트 정수, 실수 그림을 밝기 비율대로 8비트로 줄인다(convert는 255가 넘는 값을 잘라 버린다)."""
    import numpy as np
    a = np.asarray(img, dtype=np.float64)
    a = np.where(np.isfinite(a), a, 0)
    top = a.max()
    if img.mode.startswith("I;16"):
        full = 65535
    elif img.mode == "F" and top <= 16:  # 0~1 그림은 HDR이나 크기 바꾸기로 1을 넘기도 한다. 넘는 만큼은 흰색이 된다
        full = 1  # 최댓값만으로는 확실하지 않아, 16을 넘는 HDR은 어둡게, 16 이하뿐인 0~255 그림은 밝게 나온다
    else:  # 정수와 실수 그림은 가장 밝은 값이 파일에 적혀 있지 않아, 담긴 값으로 8비트, 16비트, 그 이상을 가른다
        full = next((n for n in (255, 65535) if top <= n), top)
    out = Image.fromarray((np.clip(a / full, 0, 1) * 255 + 0.5).astype("uint8"))
    clear = img.info.get("transparency")  # PNG가 투명하다고 정한 회색 값
    if isinstance(clear, int):
        out.putalpha(Image.fromarray(((a != clear) * 255).astype("uint8")))
    return out


def remove_bg(img, progress):
    img = ImageOps.exif_transpose(img)
    if img.mode[0] in "IF":
        img = gray_to_8bit(img)
    if "A" in img.getbands() or "transparency" in img.info:
        img = img.convert("RGBA")
    elif img.mode != "RGB":
        img = img.convert("RGB")
    if (img.info.get("icc_profile") or b"")[16:20] != b"RGB ":
        img.info.pop("icc_profile", None)  # CMYK나 회색조용 프로파일은 RGB로 바꾼 결과에 맞지 않는다
    if img.mode == "RGBA" and not img.getchannel("A").getextrema()[1]:
        img = img.convert("RGB")  # 알파 칸을 0으로 비워 둔 채 넣는 프로그램이 있다. 전부 0이면 불투명한 이미지로 본다
    if img.mode == "RGBA" and already_transparent(img):
        return img, True
    sess = get_session(progress)
    progress(tr("working"))
    mask = predict_mask(sess, img)
    if img.mode == "RGBA":
        mask = ImageChops.multiply(img.getchannel("A"), mask)
    img.putalpha(mask)
    return img, False


def already_transparent(img):
    """Only near-zero alpha (0–9) counts as background for the 5% rule."""
    hist = img.getchannel("A").histogram()
    return sum(hist[:10]) * 20 > img.width * img.height


def trim_empty(img):
    """알파가 있는 곳만 남게 네모로 자른다. 전부 투명하면 그대로 둔다."""
    # 모델이 빈 배경에 남기는 얼룩은 거의 알파 1~3이다. 5부터 남기면 잘린 자리도 불투명도 2%를 넘지 않는다.
    box = img.getchannel("A").point(lambda a: 255 if a >= 5 else 0).getbbox()
    return img.crop(box) if box else img


@contextmanager
def open_clipboard(hwnd=0):
    for attempt in range(10):
        try:
            wcb.OpenClipboard(hwnd)
        except pywintypes.error:
            if attempt == 9:
                raise RuntimeError(tr("clipboard_error")) from None
            time.sleep(0.1)
        else:
            break
    try:
        yield
    finally:
        wcb.CloseClipboard()


def decode(opener, source):
    """(끝까지 읽은 이미지 또는 None, 이미지인데 못 읽었는지). 앞부분만 멀쩡한 것도 여기서 걸러야 다음 형식으로 넘어간다."""
    try:
        img = opener(source)
        try:
            img.load()
        except BaseException:
            img.close()
            raise
        return img, False
    except MemoryError:
        raise
    except UnidentifiedImageError:
        return None, False
    except Exception as e:  # Pillow는 망가진 이미지에 OSError 말고도 SyntaxError, struct.error 등 여러 예외를 낸다
        log(f"could not read image: {e!r}")
        return None, True


def read_clipboard_image():
    """(이미지, 클립보드 순서 번호, 못 읽은 이미지가 있었는지)"""
    unreadable = False
    for fmt, decoder in ((PNG_FORMAT, Image.open),
                         (win32con.CF_DIBV5, BmpImagePlugin.DibImageFile),
                         (win32con.CF_DIB, BmpImagePlugin.DibImageFile)):
        if not wcb.IsClipboardFormatAvailable(fmt):
            continue
        with open_clipboard():
            try:
                data = wcb.GetClipboardData(fmt)
            except pywintypes.error:
                unreadable = True
                continue
            # Rendering may update the sequence number, so read it after GetClipboardData.
            # 닫힐 때 형식을 만들어 넣는 앱은 그때도 번호가 올라, 새 복사로 보고 결과를 버릴 수 있다(한계).
            stamp = wcb.GetClipboardSequenceNumber()
        img, _ = decode(decoder, io.BytesIO(data))
        if img:
            return img, stamp, False
        unreadable = True
    with open_clipboard():
        try:
            paths = wcb.GetClipboardData(win32con.CF_HDROP) if wcb.IsClipboardFormatAvailable(win32con.CF_HDROP) else ()
        except pywintypes.error:
            paths, unreadable = (), True
        stamp = wcb.GetClipboardSequenceNumber()
    for path in paths:
        if os.path.isdir(path):
            continue
        img, damaged = decode(Image.open, path)
        if img:
            return img, stamp, False
        unreadable = unreadable or damaged
    return None, stamp, unreadable


def dibv5_bytes(img):
    w, h = img.size
    px = img.transpose(Image.FLIP_TOP_BOTTOM).tobytes("raw", "BGRA")
    header = struct.pack(
        "<IiiHHIIiiII" "IIII" "I" "36s" "III" "IIII",
        124, w, h, 1, 32, 3, len(px), 2835, 2835, 0, 0,
        0x00FF0000, 0x0000FF00, 0x000000FF, 0xFF000000,
        0x73524742,
        b"\0" * 36,
        0, 0, 0,
        4, 0, 0, 0,
    )
    return header + px


def dib_bytes_on_white(img):
    bg = Image.new("RGB", img.size, (255, 255, 255))
    bg.paste(img, mask=img.split()[3])
    w, h = bg.size
    stride = (w * 3 + 3) & ~3
    raw = bg.transpose(Image.FLIP_TOP_BOTTOM).tobytes("raw", "BGR", stride, 1)
    header = struct.pack("<IiiHHIIiiII", 40, w, h, 1, 24, 0, len(raw), 2835, 2835, 0, 0)
    return header + raw


def write_clipboard_image(img, stamp, hwnd):
    buf = io.BytesIO()
    img.save(buf, "PNG")
    png = buf.getvalue()
    v5 = dibv5_bytes(img)
    dib = dib_bytes_on_white(img)
    with open_clipboard(hwnd):
        # The check and EmptyClipboard share one lock, including after any retry.
        if not stamp or wcb.GetClipboardSequenceNumber() != stamp:
            return "changed"
        saved, missed = snapshot_clipboard()
        global last_restore_dropped_other
        last_restore_dropped_other = has_other_formats()
        wcb.EmptyClipboard()
        written = []
        for fmt, data in ((PNG_FORMAT, png), (win32con.CF_DIBV5, v5), (win32con.CF_DIB, dib)):
            try:
                wcb.SetClipboardData(fmt, data)
                written.append(fmt)
            except pywintypes.error as e:
                log(f"clipboard write failed for format {fmt}: {e!r}")
        if not written:
            # 결과를 하나도 못 넣었으면 원래 복사한 것 가운데 보관한 형식을 되돌린다.
            restored = put_back(saved)
            # 보관하지 못한 형식(missed)도 되돌릴 대상에 넣어 판정한다. 하나라도 빠지면 '전부 되돌림'이 아니다.
            if saved and restored == len(saved) and not missed:
                return "restored"
            return "partial_restore" if restored else "lost"
    keep_original(saved, missed, hwnd, True)
    return "ok" if len(written) == 3 else "partial"


def put_back(saved):
    """snapshot_clipboard가 보관한 형식을 다시 넣고, 넣은 개수를 돌려준다. EmptyClipboard 뒤에 부른다."""
    restored = 0
    for fmt, data in saved:
        try:
            wcb.SetClipboardData(fmt, data)
            restored += 1
        except pywintypes.error as e:
            log(f"clipboard restore failed for format {fmt}: {e!r}")
    return restored


# 마지막으로 누끼를 딴 그림의 원본: (snapshot_clipboard가 보관한 형식, 그때 읽지 못한 형식 수,
# 우리가 넣은 뒤의 클립보드 번호, 지금 클립보드에 누끼 결과가 있는지).
# 메모리에만 둔다. 번호가 달라지면 사용자가 다른 것을 복사한 것이라 버린다.
_original = None
_original_lock = threading.Lock()


def keep_original(saved, missed, hwnd, is_result):
    """클립보드를 닫은 뒤에 부른다. 닫을 때 번호가 오르는 경우가 있어도 우리 번호로 적히게 한다."""
    global _original
    with _original_lock:
        stamp = wcb.GetClipboardSequenceNumber()
        # 번호를 읽기 전에 다른 앱이 새로 복사했으면 주인이 바뀌어 있다
        try:
            ours = wcb.GetClipboardOwner() == hwnd
        except pywintypes.error:  # 주인 없이 바뀌었다
            ours = False
        _original = (saved, missed, stamp, is_result) if saved and ours else None


def current_original():
    """지금 되돌릴 수 있는 원본 또는 None. 클립보드가 바뀌었으면 원본을 버린다."""
    global _original
    with _original_lock:
        if _original and wcb.GetClipboardSequenceNumber() != _original[2]:
            _original = None
        return _original


def copy_original(hwnd):
    global _original
    original = current_original()
    if not original:
        return False, tr("original_changed")
    saved, missed, stamp, is_result = original
    with open_clipboard(hwnd):
        if wcb.GetClipboardSequenceNumber() != stamp:
            return False, tr("original_changed")
        current, unread = snapshot_clipboard()
        wcb.EmptyClipboard()
        restored = put_back(saved)
        kept = 0 if restored else put_back(current)
    done = restored == len(saved)
    if done:
        with _original_lock:
            _original = None
    else:
        keep_original(saved, missed, hwnd, is_result and kept > 0)  # 다시 눌러 볼 수 있게 남긴다
    if not restored:
        if not kept:
            return False, tr("original_lost")
        return False, tr("original_failed_partial" if unread or kept < len(current) else "original_failed")
    if missed or not done:
        text = "original_partial"
    else:
        text = "original_files" if saved[0][0] == win32con.CF_HDROP else "original_done"  # 그림이 있으면 그림이 앞이다
    return done, tr(text) + (tr("clip_other_formats") if last_restore_dropped_other else "")


# 되돌리는 형식: 이미지(PNG, DIBV5, DIB), 탐색기 파일 목록, 글자. 클립보드의 나머지 형식(HTML, 앱 전용 형식,
# 비트맵 핸들 같은 GDI 객체, 늦게 만들어지는 형식)은 바이트로 안전하게 복제할 수 없어서 보관하지 않는다.
# 글자를 넣으면 Windows가 나머지 글자 형식과 언어 표시를 만들어 준다
TEXT_FAMILY = {win32con.CF_UNICODETEXT, win32con.CF_TEXT, win32con.CF_OEMTEXT, win32con.CF_LOCALE}
IMAGE_FAMILY = {win32con.CF_BITMAP, win32con.CF_DIB, win32con.CF_DIBV5, win32con.CF_PALETTE, win32con.CF_HDROP}
last_restore_dropped_other = False
# 글자에 붙은 "기록에 남기지 말라"는 표시. 같이 되돌려야 되돌린 글자가 클립보드 기록에 남지 않는다
PRIVACY = tuple(wcb.RegisterClipboardFormat(n) for n in (
    "ExcludeClipboardContentFromMonitorProcessing", "CanIncludeInClipboardHistory", "CanUploadToCloudClipboard"))


def has_other_formats():
    """되돌리는 형식 말고 다른 형식이 같이 있었는지(되돌리지 못한다고 정확히 알리려고). 클립보드가 열린 상태에서 부른다."""
    # 탐색기는 파일 목록에 늘 탐색기용 형식을 붙인다. 그림 없이 파일만 있으면 세지 않는다.
    files_only = wcb.IsClipboardFormatAvailable(win32con.CF_HDROP) and not any(
        wcb.IsClipboardFormatAvailable(f) for f in (PNG_FORMAT, win32con.CF_DIBV5, win32con.CF_DIB))
    if files_only:
        return False
    fmt = 0
    try:
        while True:
            fmt = wcb.EnumClipboardFormats(fmt)
            if not fmt:
                return False
            if fmt not in IMAGE_FAMILY | TEXT_FAMILY | {PNG_FORMAT, *PRIVACY}:
                return True
    except pywintypes.error:
        return False


def dropfiles_bytes(paths):
    names = ("\0".join(paths) + "\0\0").encode("utf-16-le")
    return struct.pack("<IiiII", 20, 0, 0, 0, 1) + names


def snapshot_clipboard():
    """EmptyClipboard 전에 원래 이미지를 보관한다. 클립보드가 열린 상태에서 부른다.

    (보관한 형식 목록, 있었지만 읽지 못한 형식 수)를 돌려준다. 읽지 못한 형식이 있어도 작업은 계속한다:
    결과를 넣는 데 성공하면 원본은 어차피 바뀌고, 실패해서 되돌릴 때만 '일부만 되돌림'으로 정확히 알린다.
    """
    saved, missed = [], 0
    for fmt in (PNG_FORMAT, win32con.CF_DIBV5, win32con.CF_DIB):
        if wcb.IsClipboardFormatAvailable(fmt):
            try:
                saved.append((fmt, wcb.GetClipboardData(fmt)))
            except pywintypes.error as e:
                missed += 1
                log(f"could not keep clipboard format {fmt}: {e!r}")
    if wcb.IsClipboardFormatAvailable(win32con.CF_HDROP):
        try:
            saved.append((win32con.CF_HDROP, dropfiles_bytes(wcb.GetClipboardData(win32con.CF_HDROP))))
        except pywintypes.error as e:
            missed += 1
            log(f"could not keep clipboard file list: {e!r}")
    for fmt in (win32con.CF_UNICODETEXT, *PRIVACY):
        if not wcb.IsClipboardFormatAvailable(fmt):
            continue
        try:  # 그림과 파일 뒤에 둔다. copy_original이 첫 항목으로 안내 문구를 고른다
            saved.append((fmt, wcb.GetClipboardData(fmt)))
        except pywintypes.error as e:
            missed += 1
            log(f"could not keep clipboard format {fmt}: {e!r}")
    return saved, missed


def process_clipboard(hwnd, progress=lambda s: None):
    original = current_original()
    if original and original[3]:  # 클립보드에 우리가 넣은 결과가 그대로 있다
        return True, tr("skipped_result")
    img, stamp, unreadable = read_clipboard_image()
    if img is None:
        return False, tr("bad_image" if unreadable else "no_image")
    t = time.monotonic()
    with img:
        out, skipped = remove_bg(img, progress)
    if skipped:
        return True, tr("skipped")
    if "trim" in config:
        out = trim_empty(out)
    result = write_clipboard_image(out, stamp, hwnd)
    log(f"processed in {time.monotonic() - t:.1f}s ({result})")  # 알림에는 걸린 시간을 적지 않는다
    if result == "changed":
        return False, tr("clipboard_changed")
    if result in ("restored", "partial_restore"):
        extra = tr("clip_other_formats") if last_restore_dropped_other else ""
        return False, tr("clip_" + result) + extra
    if result == "lost":
        return False, tr("clip_lost")
    if result == "partial":
        return True, tr("clip_partial")
    return True, tr("done")


# 아이콘 그림은 draw_icon 한 곳에서 정한다. clipnukki.ico(실행 파일, 설정 창, 쉬는 중 트레이)는 make_icon으로 만든 것이다.
ICON_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def draw_icon(s, state="idle"):
    """s×s 아이콘. state는 'idle', 'work'(주황 바탕에 흰 고리), 'done'(초록 체크), 'fail'(빨간 느낌표).

    16배로 그려 줄인다. 24 미만은 산을 빼고 해 자리를 따로 잡는다."""
    u = s * 16
    blue, yellow, white = (58, 98, 224, 255), (255, 201, 51, 255), (255, 255, 255, 255)
    im = Image.new("RGBA", (u, u), {"work": (222, 138, 0, 255), "done": (24, 140, 76, 255), "fail": (206, 48, 48, 255)}.get(state, blue))
    d = ImageDraw.Draw(im)

    def circle(center, radius, fill):
        d.ellipse([(center - radius) * u, (center - radius) * u, (center + radius) * u, (center + radius) * u], fill=fill)

    if state == "work":
        d.arc([.2 * u, .2 * u, .8 * u, .8 * u], -60, 210, fill=white, width=max(2 * 16, int(.14 * u)))
    elif state == "done":
        width = max(2 * 16, int(.13 * u))
        points = [(.24 * u, .53 * u), (.43 * u, .71 * u), (.77 * u, .32 * u)]
        d.line(points, fill=white, width=width, joint="curve")
        for x, y in points:
            d.ellipse([x - width / 2, y - width / 2, x + width / 2, y + width / 2], fill=white)
    elif state == "fail":
        width = max(2 * 16, int(.13 * u))
        d.rounded_rectangle([u / 2 - width / 2, .18 * u, u / 2 + width / 2, .60 * u], width * .4, fill=white)
        d.ellipse([u / 2 - width * .6, .69 * u, u / 2 + width * .6, .69 * u + width * 1.2], fill=white)
    else:
        center = .315 if s >= 24 else .345
        circle(center, .16 if s >= 24 else .17, yellow)
        if s >= 24:
            d.polygon([(0, u), (0, .86 * u), (.27 * u, .60 * u), (.56 * u, .86 * u), (.56 * u, u)], fill=(140, 172, 255, 255))
        cell = max(4, round(s * .235))  # 바둑판 한 칸
        start = s - 2 * cell
        edge = (start - max(1, round(s * .045))) * 16  # 산과 바둑판 사이의 틈
        d.rectangle([edge, edge, u, u], fill=blue)
        for i in range(2):
            for j in range(2):
                d.rectangle([(start + i * cell) * 16, (start + j * cell) * 16,
                             (start + (i + 1) * cell) * 16 - 1, (start + (j + 1) * cell) * 16 - 1],
                            fill=white if (i + j) % 2 == 0 else (150, 164, 190, 255))
    rounded = Image.new("L", (u, u), 0)
    ImageDraw.Draw(rounded).rounded_rectangle([0, 0, u - 1, u - 1], .2 * u, fill=255)
    im.putalpha(rounded)
    return im.resize((s, s), Image.Resampling.LANCZOS)


def make_icon(path):
    frames = [draw_icon(s) for s in ICON_SIZES]
    frames[-1].save(path, "ICO", sizes=[(s, s) for s in ICON_SIZES], append_images=frames[:-1])


def load_icon(state, size):
    """트레이에 쓸 아이콘 핸들. 쉬는 중은 앱 파일의 그림을 읽고 나머지는 그 자리에서 그린다. 못 만들면 0."""
    if state == "idle":
        return win32gui.LoadImage(0, icon_file(), win32con.IMAGE_ICON, size, size, win32con.LR_LOADFROMFILE)
    buf = io.BytesIO()
    draw_icon(size, state).save(buf, "PNG")
    data = buf.getvalue()
    create = windll.user32.CreateIconFromResourceEx
    create.restype = wintypes.HANDLE
    return create(data, len(data), True, 0x00030000, size, size, 0) or 0


def startup_dir():
    return os.path.join(os.environ.get("APPDATA", ""), "Microsoft", "Windows", "Start Menu", "Programs", "Startup")


def autostart_target():
    """실행 파일과 인자. EXE는 자기 자신, 개인판은 지금 쓰는 pythonw와 .pyw."""
    if getattr(sys, "frozen", False):
        return sys.executable, ""
    exe = sys.executable
    if exe.lower().endswith("python.exe"):
        exe = exe[:-10] + "pythonw.exe"
    return exe, '"' + os.path.abspath(sys.argv[0]) + '"'


def registered_exe():
    """Run 키에 적힌 실행 파일 경로. 등록돼 있지 않으면 None."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            command = str(winreg.QueryValueEx(k, APP)[0])
    except OSError:
        return None
    return command.split('"')[1] if command.startswith('"') else command


def autostart_enabled():
    if PERSONAL_DIR:
        return os.path.isfile(os.path.join(startup_dir(), PERSONAL_LNK))
    return os.path.isfile(registered_exe() or "")


def repair_autostart():
    """실행 파일을 옮겨 자동 시작에 적힌 옛 경로가 없어졌으면 지금 경로로 고친다. 옛 파일이 아직 있으면 그대로 둔다."""
    if PERSONAL_DIR or registered_exe() is None or autostart_enabled():
        return
    try:
        set_autostart(True)
        log("startup entry updated to the current location")
    except OSError as e:
        log(f"could not update startup entry: {e!r}")


def set_autostart(on):
    """공개판은 현재 사용자 Run 키, 개인판은 기존 시작프로그램 바로가기. 이미 있는 바로가기는 다시 쓰지 않는다."""
    exe, args = autostart_target()
    if PERSONAL_DIR:
        lnk = os.path.join(startup_dir(), PERSONAL_LNK)
        if on and not os.path.isfile(lnk):
            link = pythoncom.CoCreateInstance(shell.CLSID_ShellLink, None, pythoncom.CLSCTX_INPROC_SERVER,
                                              shell.IID_IShellLink)
            link.SetPath(exe)
            link.SetArguments(args)
            link.SetWorkingDirectory(str(PERSONAL_DIR))
            link.SetShowCmd(win32con.SW_SHOWMINNOACTIVE)
            link.QueryInterface(pythoncom.IID_IPersistFile).Save(lnk, 0)
        elif not on and os.path.isfile(lnk):
            os.remove(lnk)
        return
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
        if on:
            winreg.SetValueEx(k, APP, 0, winreg.REG_SZ, f'"{exe}" {args}'.strip())
        else:
            try:
                winreg.DeleteValue(k, APP)
            except FileNotFoundError:
                pass


def dpi():
    return windll.user32.GetDpiForSystem()


def scale(v):
    return v * dpi() // 96


class SCROLLINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("fMask", wintypes.UINT), ("nMin", ctypes.c_int), ("nMax", ctypes.c_int),
                ("nPage", wintypes.UINT), ("nPos", ctypes.c_int), ("nTrackPos", ctypes.c_int)]


CHECK_INDENT = 18  # 체크, 라디오 단추의 왼쪽에서 글이 시작하는 곳까지(96 DPI). 밑의 작은 설명 글도 여기서 시작한다


class NMHDR(ctypes.Structure):  # 64비트에서 뒤에 4바이트가 비므로 따로 묶어야 다음 칸 자리가 맞는다
    _fields_ = [("hwndFrom", wintypes.HWND), ("idFrom", ctypes.c_size_t), ("code", ctypes.c_int)]


class NMCUSTOMDRAW(ctypes.Structure):
    _anonymous_ = ("head",)
    _fields_ = [("head", NMHDR), ("stage", wintypes.DWORD), ("hdc", wintypes.HDC), ("rc", wintypes.RECT),
                ("item", ctypes.c_size_t), ("state", wintypes.UINT), ("param", wintypes.LPARAM)]


class GLYPHMETRICS(ctypes.Structure):
    _fields_ = [("width", wintypes.UINT), ("height", wintypes.UINT), ("origin", wintypes.POINT),
                ("step_x", ctypes.c_short), ("step_y", ctypes.c_short)]


def glyph_middle(hdc, text):
    """글 줄의 맨 위에서 글자 몸통 가운데까지의 픽셀.

    영문은 대문자 'H'(위 끝에서 밑선까지), 한글이 있으면 그 글의 글자들을 재서 가장 높은 위 끝과 아래 끝의 가운뎃값을 쓴다.
    받침과 획 모양에 따라 글자마다 아래 끝이 1~2px 달라서 한 글자만 재면 어긋난다."""
    identity = (ctypes.c_short * 8)(0, 1, 0, 0, 0, 0, 0, 1)  # MAT2 단위 행렬

    def edges(letter):
        glyph = GLYPHMETRICS()
        windll.gdi32.GetGlyphOutlineW(wintypes.HDC(hdc), ord(letter), 0, ctypes.byref(glyph), 0, None, identity)
        return glyph.origin.y, glyph.origin.y - glyph.height  # 밑선에서 위로 잰 값

    hangul = [edges(c) for c in text if "가" <= c <= "힣"]
    if hangul:
        top, bottom = max(t for t, _ in hangul), sorted(b for _, b in hangul)[len(hangul) // 2]
    else:
        top, bottom = edges("H")[0], 0
    return win32gui.GetTextMetrics(hdc)["Ascent"] - (top + bottom) / 2


def draw_check(hdc, rect, theme, box, indent, text, radio, checked, item_state, focus):
    """체크 상자나 라디오 단추 하나를 그린다. Windows 기본 그림은 배율에 따라 글이 상자보다 1~4px 어긋난다."""
    left, top, right, bottom = rect
    win32gui.FillRect(hdc, rect, win32gui.GetSysColorBrush(win32con.COLOR_BTNFACE))
    box_top = top + (bottom - top - box) // 2
    place = (left, box_top, left + box, box_top + box)
    disabled, pressed, hot = item_state & 0x4, item_state & 0x1, item_state & 0x40  # CDIS_*
    state = (4 if disabled else 3 if pressed else 2 if hot else 1) + (4 if checked else 0)
    ctypes.WinDLL("uxtheme").DrawThemeBackground(wintypes.HANDLE(theme), wintypes.HDC(hdc), 2 if radio else 3,
                                                 state, ctypes.byref(wintypes.RECT(*place)), None)
    text_top = int(box_top + box / 2 - glyph_middle(hdc, text))  # 반 픽셀은 올린다(150%에서 한글이 내려앉지 않게)
    win32gui.SetBkMode(hdc, win32con.TRANSPARENT)
    win32gui.SetTextColor(hdc, win32api.GetSysColor(win32con.COLOR_GRAYTEXT if disabled else win32con.COLOR_WINDOWTEXT))
    width, height = win32gui.GetTextExtentPoint32(hdc, text)
    words = (left + indent, text_top, right, text_top + height)
    win32gui.DrawText(hdc, text, -1, words, win32con.DT_SINGLELINE | win32con.DT_NOPREFIX | win32con.DT_NOCLIP)
    if focus:
        win32gui.SetTextColor(hdc, win32api.GetSysColor(win32con.COLOR_WINDOWTEXT))
        win32gui.DrawFocusRect(hdc, (words[0] - 1, max(top, text_top), min(right, words[0] + width + 1),
                                     min(bottom, text_top + height)))


def work_area():
    """마우스가 있는 모니터(트레이 메뉴를 연 곳)의 작업 표시줄을 뺀 영역, 화면 픽셀."""
    try:
        monitor = win32api.MonitorFromPoint(win32gui.GetCursorPos(), win32con.MONITOR_DEFAULTTONEAREST)
        return win32api.GetMonitorInfo(monitor)["Work"]
    except (pywintypes.error, win32gui.error):
        return 0, 0, win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1)


def to_front(hwnd):
    """창을 앞으로 가져온다. Windows가 거부하면 False(pywin32는 이때 예외를 낸다)."""
    try:
        win32gui.SetForegroundWindow(hwnd)
        return True
    except win32gui.error:
        return False


class SettingsWindow:
    """트레이 메뉴의 설정 창. 값은 Tray의 set_*와 config.json 하나로 저장한다.

    위에서부터 준비 상태(받기 진행), 쓰는 법(단축키), 모델 비교, 자주 쓰는 설정, 고급 설정(접힘), 저장 안내 순서다.
    줄(row)마다 보이는지 여부가 바뀌면 place()가 아래 줄을 당기고 창 높이를 맞춘다.
    """
    CLASS = "ClipNukkiSettings"
    ID_LITE, ID_GENERAL, ID_GET, ID_CHANGE, ID_OPEN, ID_DEFAULT, ID_AUTO, ID_LANG, ID_CLOSE = range(2001, 2010)
    ID_ADVANCED, ID_HOTKEY, ID_NO_HOTKEY, ID_TRIM = 2010, 2011, 2012, 2013
    TIMER = 1
    WIDTH = 560
    current = None
    windows = {}
    panes = {}
    last_note = ""
    last_tone = "ok"
    expanded = False
    waiting = None  # 새 단축키를 기다리는 동안 그 자리에 보일 문구 키
    clicked = None  # 마지막으로 일한 (줄, 메시지 시각)
    cancel_shown = False  # "지금 받기" 자리에 지금 "취소"가 있는지

    @classmethod
    def show(cls, tray):
        if cls.current and win32gui.IsWindow(cls.current.hwnd):
            win32gui.ShowWindow(cls.current.hwnd, win32con.SW_RESTORE)
            to_front(cls.current.hwnd)
            return
        cls.current = cls(tray)

    def __init__(self, tray):
        self.tray = tray
        hinst = win32api.GetModuleHandle(None)
        try:
            windll.comctl32.InitCommonControls()
        except OSError:
            pass
        try:
            wc = win32gui.WNDCLASS()
            wc.hInstance = hinst
            wc.lpszClassName = self.CLASS
            wc.hbrBackground = win32con.COLOR_BTNFACE + 1
            wc.hCursor = win32gui.LoadCursor(0, win32con.IDC_ARROW)
            wc.lpfnWndProc = {m: self.dispatch(name) for m, name in (
                (win32con.WM_COMMAND, "on_command"), (win32con.WM_TIMER, "on_timer"),
                (win32con.WM_DESTROY, "on_destroy"), (win32con.WM_NCDESTROY, "on_ncdestroy"),
                (win32con.WM_CLOSE, "on_close"), (win32con.WM_CTLCOLORSTATIC, "on_color"),
                (win32con.WM_VSCROLL, "on_vscroll"), (win32con.WM_MOUSEWHEEL, "on_wheel"),
                (win32con.WM_HSCROLL, "on_hscroll"), (win32con.WM_KILLFOCUS, "on_killfocus"),
                (win32con.WM_ACTIVATE, "on_activate"),
                (0x020E, "on_hwheel"))}  # WM_MOUSEHWHEEL
            win32gui.RegisterClass(wc)
            # 스크롤되는 위쪽 영역. 안의 컨트롤 알림은 창으로 넘긴다.
            pc = win32gui.WNDCLASS()
            pc.hInstance = hinst
            pc.lpszClassName = self.CLASS + "Pane"
            pc.hbrBackground = win32con.COLOR_BTNFACE + 1
            pc.hCursor = win32gui.LoadCursor(0, win32con.IDC_ARROW)
            pc.lpfnWndProc = {m: self.dispatch(name, pane=True) for m, name in (
                (win32con.WM_COMMAND, "on_command"), (win32con.WM_CTLCOLORSTATIC, "on_color"),
                (win32con.WM_MOUSEWHEEL, "on_wheel"), (0x020E, "on_hwheel"), (win32con.WM_NOTIFY, "on_notify"))}
            win32gui.RegisterClass(pc)
        except win32gui.error:
            pass
        self.style = win32con.WS_CAPTION | win32con.WS_SYSMENU | win32con.WS_MINIMIZEBOX | win32con.WS_VSCROLL | win32con.WS_HSCROLL
        self.hwnd = win32gui.CreateWindowEx(win32con.WS_EX_CONTROLPARENT, self.CLASS, tr("set_title"), self.style,
                                            0, 0, 100, 100, 0, 0, hinst, None)
        SettingsWindow.windows[self.hwnd] = self
        self.pane = win32gui.CreateWindowEx(win32con.WS_EX_CONTROLPARENT, self.CLASS + "Pane", "",
                                            win32con.WS_CHILD | win32con.WS_VISIBLE, 0, 0, 10, 10, self.hwnd, 0, hinst, None)
        SettingsWindow.panes[self.pane] = self
        self.scroll = self.hscroll = 0
        self.view_h = self.content_h = self.view_w = self.content_w = 0
        self.pinning = False
        metrics = win32gui.SystemParametersInfo(win32con.SPI_GETNONCLIENTMETRICS)
        face = metrics["lfMessageFont"]
        face.lfHeight = face.lfHeight * dpi() // windll.user32.GetDpiForSystem()
        self.font = win32gui.CreateFontIndirect(face)
        face.lfWeight = 700
        self.bold = win32gui.CreateFontIndirect(face)
        face.lfWeight = 400
        face.lfHeight = face.lfHeight * 9 // 10
        self.small = win32gui.CreateFontIndirect(face)
        self.icons = []
        path = icon_file()
        for size, which in ((win32api.GetSystemMetrics(win32con.SM_CXSMICON), 0),
                            (win32api.GetSystemMetrics(win32con.SM_CXICON), 1), (scale(32), None)):
            try:
                icon = win32gui.LoadImage(0, path, win32con.IMAGE_ICON, size, size, win32con.LR_LOADFROMFILE)
            except win32gui.error:
                icon = 0
            self.icons.append(icon)
            if icon and which is not None:
                win32gui.SendMessage(self.hwnd, win32con.WM_SETICON, which, icon)
        self.colors = {}
        self.rows = []
        self.checks = {}  # 직접 그리는 체크 상자(False)와 라디오 단추(True)
        self.layout_key = None
        self.last_layout = (set(), False)
        self.build()
        self.refresh()
        rect = win32gui.GetWindowRect(self.hwnd)
        left, top, right, bottom = work_area()
        x = max(left, left + (right - left - (rect[2] - rect[0])) // 2)
        y = max(top, top + (bottom - top - (rect[3] - rect[1])) // 2)
        win32gui.SetWindowPos(self.hwnd, 0, x, y, 0, 0, win32con.SWP_NOSIZE | win32con.SWP_NOZORDER)
        win32gui.ShowWindow(self.hwnd, win32con.SW_SHOW)
        windll.user32.SetTimer(self.hwnd, self.TIMER, 500, None)
        to_front(self.hwnd)

    @staticmethod
    def dispatch(name, pane=False):
        """창 클래스는 한 번만 등록되므로 메시지를 그 창의 인스턴스로 보낸다."""
        def proc(hwnd, msg, wparam, lparam):
            window = (SettingsWindow.panes if pane else SettingsWindow.windows).get(hwnd)
            if window is None:
                return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)
            return getattr(window, name)(hwnd, msg, wparam, lparam)
        return proc

    # 배치 -------------------------------------------------------------
    def row(self, name, height):
        self.rows.append({"name": name, "height": height, "items": [], "pinned": self.pinning})

    def add(self, cls, text, cid, x, dy, w, h, style=0, font=None):
        parent = self.hwnd if self.rows[-1]["pinned"] else self.pane
        hwnd = win32gui.CreateWindowEx(
            0, cls, text, win32con.WS_CHILD | style, 0, 0, scale(w), scale(h), parent, cid, 0, None)
        win32gui.SendMessage(hwnd, win32con.WM_SETFONT, font or self.font, 1)
        self.rows[-1]["items"].append((hwnd, x, dy, w, h))
        return hwnd

    def label(self, text, x, dy, w, h=18, color=None, bold=False, style=0, font=None):
        hwnd = self.add("STATIC", text, 0, x, dy, w, h, style | 0x80, self.bold if bold else font)  # SS_NOPREFIX
        if color:
            self.colors[hwnd] = color
        return hwnd

    def separator(self):
        self.row("sep", 14)
        self.add("STATIC", "", 0, 16, 6, self.WIDTH - 32, 2, 0x10)  # SS_ETCHEDHORZ

    def build(self):
        tab, grp = win32con.WS_TABSTOP, win32con.WS_GROUP
        W = self.WIDTH
        self.row("status", 46)
        self.logo = self.add("STATIC", "", 0, 16, 0, 32, 32, 0x3 | 0x40)  # SS_ICON | SS_CENTERIMAGE
        if self.icons[2]:
            win32gui.SendMessage(self.logo, 0x0170, self.icons[2], 0)  # STM_SETICON
        self.status = self.label("", 60, 7, W - 76, 36, color="status")
        self.row("action", 40)
        self.get = self.add("BUTTON", "", self.ID_GET, 60, 0, 190, 28, win32con.BS_PUSHBUTTON | tab | grp)
        self.progress = self.add("msctls_progress32", "", 0, 262, 7, W - 278, 14)
        self.separator()
        self.row("how", 62)
        self.label(tr("how"), 16, 0, W - 32, bold=True)
        self.label(tr("how1"), 28, 22, W - 44)
        self.how2 = self.label("", 28, 42, W - 44)
        self.row("hotkey", 34)
        self.hotkey = self.label("", 40, 6, W - 252)
        self.choose = self.add("BUTTON", "", self.ID_HOTKEY, W - 106, 0, 90, 28, win32con.BS_PUSHBUTTON | tab | grp)
        self.clear = self.add("BUTTON", tr("hk_clear"), self.ID_NO_HOTKEY, W - 106, 0, 90, 28,
                              win32con.BS_PUSHBUTTON | tab)
        self.row("how3", 44)
        self.label(tr("how3"), 28, 0, W - 44)
        self.label(tr("how_tip"), 28, 22, W - 44, color="gray")
        self.separator()
        self.row("model", 108)
        self.label(tr("set_quality"), 16, 0, W - 32, bold=True)
        self.radio = {}
        for i, (key, cid) in enumerate((("lite", self.ID_LITE), ("general", self.ID_GENERAL))):
            dy = 24 + i * 42
            self.radio[key] = self.add("BUTTON", "", cid, 28, dy, W - 44, 20,  # 글은 상태가 바뀌므로 refresh가 적는다
                                       win32con.BS_AUTORADIOBUTTON | tab | (grp if i == 0 else 0))
            self.checks[self.radio[key]] = True
            self.label(tr("mem", gb=MODELS[key]["mem_gb"]), 28 + CHECK_INDENT, dy + 20, W - 44 - CHECK_INDENT, 16,
                       color="gray", font=self.small)
        self.row("hint", 40)
        self.label(tr("hint"), 28, 0, W - 44, 34, color="gray")
        self.row("lowmem", 40)
        self.lowmem = self.label("", 28, 0, W - 44, 34, color="warn")
        self.separator()
        self.row("general", 118)
        check = win32con.BS_AUTOCHECKBOX | tab | grp
        self.auto = self.add("BUTTON", tr("set_autostart"), self.ID_AUTO, 16, 0, W - 32, 22, check)
        self.trim = self.add("BUTTON", tr("set_trim"), self.ID_TRIM, 16, 28, W - 32, 22, check)
        self.checks.update({self.auto: False, self.trim: False})
        self.label(tr("trim_note"), 16 + CHECK_INDENT, 52, W - 32 - CHECK_INDENT, color="gray")
        # 언어와 고급 설정 단추는 한 줄이다. 콤보 상자의 높이는 글꼴이 정하므로 만든 뒤에 재서 나머지를 맞춘다
        language_name = self.label(tr("set_language"), 16, 82, 100, style=0x200)  # SS_CENTERIMAGE
        self.lang = self.add("COMBOBOX", "", self.ID_LANG, 124, 82, 200, 120,
                             win32con.CBS_DROPDOWNLIST | win32con.WS_VSCROLL | tab | grp)
        for language in LANGUAGE_IDS.values():
            win32gui.SendMessage(self.lang, win32con.CB_ADDSTRING, 0, self.language_label(language))
        _, top, _, bottom = win32gui.GetWindowRect(self.lang)
        height = (bottom - top) * 96 // dpi() or 23
        self.rows[-1]["items"] = [(h, x, dy, w, height if h == language_name else old)
                                  for h, x, dy, w, old in self.rows[-1]["items"]]
        # 누름 단추는 창보다 1칸 안쪽에 그려져, 위아래로 1칸씩 키워야 콤보 상자와 테두리가 맞는다
        self.advanced = self.add("BUTTON", "", self.ID_ADVANCED, 0, 81, 0, height + 2,
                                 win32con.BS_PUSHBUTTON | tab | grp)
        # 글자 너비에 맞춘다. 열고 닫을 때 단추가 들썩이지 않게 두 글 가운데 긴 쪽으로 잡는다
        width = -(-self.text_width(self.advanced, (tr("adv_show"), tr("adv_hide"))) * 96 // dpi()) + 24
        self.rows[-1]["items"][-1] = (self.advanced, W - 16 - width, 81, width, height + 2)
        self.row("adv", 96)
        self.label(tr("set_location"), 16, 8, W - 32, bold=True)
        self.folder = self.label("", 28, 32, W - 44, 22, style=0x1000 | 0x200 | 0x8000)  # SUNKEN|CENTERIMAGE|ENDELLIPSIS
        self.change = self.add("BUTTON", tr("set_change"), self.ID_CHANGE, 28, 62, 96, 28,
                               win32con.BS_PUSHBUTTON | tab | grp)
        self.add("BUTTON", tr("set_open"), self.ID_OPEN, 130, 62, 96, 28, win32con.BS_PUSHBUTTON | tab)
        self.reset = self.add("BUTTON", tr("set_default"), self.ID_DEFAULT, 232, 62, 96, 28,
                              win32con.BS_PUSHBUTTON | tab)
        self.row("about", 24)
        self.label("© 2026 impinethanku, MIT License", 16, 4, W - 32, color="gray")
        self.pinning = True
        self.separator()
        self.row("bottom", 44)
        self.note = self.label(self.last_note, 16, 0, W - 140, 36, color=self.last_tone)
        self.close = self.add("BUTTON", tr("set_close"), self.ID_CLOSE, W - 112, 0, 96, 28,
                              win32con.BS_DEFPUSHBUTTON | tab | grp)

    def visible_rows(self, status):
        hidden = set()
        if status == "have" and not _downloading:
            hidden.add("action")
        if not self.lowmem_text():
            hidden.add("lowmem")
        if not SettingsWindow.expanded:
            hidden.update(("adv", "about"))
        return hidden

    def text_width(self, hwnd, texts):
        """글자 너비(픽셀) 가운데 가장 긴 것."""
        hdc = win32gui.GetDC(hwnd)
        old = win32gui.SelectObject(hdc, win32gui.SendMessage(hwnd, win32con.WM_GETFONT, 0, 0))
        width = max(win32gui.GetTextExtentPoint32(hdc, text)[0] for text in texts)
        win32gui.SelectObject(hdc, old)
        win32gui.ReleaseDC(hwnd, hdc)
        return width

    def text_height(self, hwnd, w):
        """줄바꿈된 글자 높이(96 DPI 단위)."""
        hdc = win32gui.GetDC(hwnd)
        old = win32gui.SelectObject(hdc, win32gui.SendMessage(hwnd, win32con.WM_GETFONT, 0, 0))
        rc = wintypes.RECT(0, 0, scale(w), 0)
        windll.user32.DrawTextW(hdc, win32gui.GetWindowText(hwnd), -1, ctypes.byref(rc), 0x400 | 0x10 | 0x800)
        win32gui.SelectObject(hdc, old)
        win32gui.ReleaseDC(hwnd, hdc)
        return -(-rc.bottom * 96 // dpi())

    def place(self, hidden=None, progress_on=None):
        """줄을 쌓아 배치한다. 창이 모니터 작업 영역보다 길면 아래 저장 안내와 닫기 줄은 고정하고 위쪽만 스크롤한다."""
        if hidden is None:
            hidden, progress_on = self.last_layout
        self.last_layout = (hidden, progress_on)
        # 글 길이가 언어마다 다른 줄은 실제 글자 높이에 맞춘다
        for row in self.rows:
            if row["name"] == "action":
                # 받는 동안은 막대를 넓게 두고 "취소"는 그 오른쪽 끝에 보통 단추 크기로 둔다
                button, bar = (self.WIDTH - 106, 90) if progress_on else (60, 190), self.WIDTH - 174
                row["items"] = [(self.get, button[0], 0, button[1], 28), (self.progress, 60, 7, bar, 14)]
            elif row["name"] == "hotkey":
                # "정하기"와 기다리는 동안의 "취소"는 오른쪽 끝, "바꾸기"는 "지우기" 왼쪽
                button_x = self.WIDTH - (204 if "hotkey" in config and not self.waiting else 106)
                w = button_x - 48
                th = max(18, self.text_height(self.hotkey, w))
                row["items"] = [(self.hotkey, 40, max(0, (28 - th) // 2 + 1), w, th),
                                (self.choose, button_x, 0, 90, 28), row["items"][2]]
                row["height"] = max(34, th + 8)
            elif row["name"] == "status":
                # 긴 실패 안내는 두 줄을 넘는다
                hwnd, x, dy, w, h = row["items"][1]
                th = max(36, self.text_height(hwnd, w))
                row["items"][1] = (hwnd, x, dy, w, th)
                row["height"] = th + 10
            elif row["name"] in ("hint", "lowmem"):
                hwnd, x, dy, w, h = row["items"][0]
                th = max(18, self.text_height(hwnd, w))
                row["items"][0] = (hwnd, x, dy, w, th)
                row["height"] = th + 8
        content = [r for r in self.rows if not r["pinned"] and r["name"] not in hidden]
        pinned = [r for r in self.rows if r["pinned"] and r["name"] not in hidden]
        content_h = scale(14 + sum(r["height"] for r in content))
        pinned_h = scale(sum(r["height"] for r in pinned))
        left, top, right, bottom = work_area()
        frame = wintypes.RECT(0, 0, 0, 0)
        windll.user32.AdjustWindowRectEx(ctypes.byref(frame), self.style, False, 0)
        nc_w, nc_h = frame.right - frame.left, frame.bottom - frame.top
        width = scale(self.WIDTH)
        vbar_w = win32api.GetSystemMetrics(win32con.SM_CXVSCROLL)
        hbar_h = win32api.GetSystemMetrics(win32con.SM_CYHSCROLL)
        # 세로 스크롤 막대가 생기면 너비가 줄고, 가로 막대가 생기면 높이가 준다. 두 번 계산하면 정해진다.
        h_scrolling = False
        for _ in range(2):
            max_client = bottom - top - nc_h - (hbar_h if h_scrolling else 0)
            scrolling = content_h + pinned_h > max_client
            avail_w = right - left - nc_w - (vbar_w if scrolling else 0)
            h_scrolling = width > avail_w
        max_client = bottom - top - nc_h - (hbar_h if h_scrolling else 0)
        view_h = max(scale(60), max_client - pinned_h) if scrolling else content_h
        client_w = max(scale(200), min(width, avail_w))
        self.view_h, self.content_h = view_h, content_h
        self.view_w, self.content_w = client_w, width
        self.scroll = max(0, min(self.scroll, content_h - view_h)) if scrolling else 0
        self.hscroll = max(0, min(self.hscroll, width - client_w)) if h_scrolling else 0
        bar = vbar_w if scrolling else 0
        win32gui.MoveWindow(self.pane, 0, 0, client_w, view_h, False)
        moves = []
        y, py = 14, 0
        for row in self.rows:
            show = row["name"] not in hidden
            for hwnd, x, dy, w, h in row["items"]:
                on = show and (hwnd != self.progress or progress_on) and (hwnd != self.clear or "hotkey" in config and not self.waiting)
                if show:
                    x_px, w_px = scale(x) - self.hscroll, scale(w)
                    if row["pinned"]:
                        # 아래 줄(저장 안내, 닫기)은 가로로도 고정: 닫기는 보이는 오른쪽 끝에 붙이고 안내 칸은 그만큼 줄인다
                        x_px = scale(x)
                        if hwnd == self.close:
                            x_px = min(x_px, client_w - scale(w + 16))
                        elif hwnd == self.note:
                            w_px = max(scale(80), min(scale(w), client_w - scale(x) - scale(96 + 16 + 8)))
                        else:
                            w_px = min(w_px, client_w - 2 * scale(x))
                    top_px = view_h + scale(py + dy) if row["pinned"] else scale(y + dy) - self.scroll
                    win32gui.MoveWindow(hwnd, x_px, top_px, w_px, scale(h), False)
                moves.append((hwnd, on))
            if show:
                if row["pinned"]:
                    py += row["height"]
                else:
                    y += row["height"]
        for hwnd, on in moves:
            win32gui.ShowWindow(hwnd, win32con.SW_SHOWNA if on else win32con.SW_HIDE)
        info = SCROLLINFO(ctypes.sizeof(SCROLLINFO), 0x17, 0, content_h - 1, view_h, self.scroll, 0)  # RANGE|PAGE|POS|DISABLENOSCROLL
        windll.user32.SetScrollInfo(self.hwnd, win32con.SB_VERT, ctypes.byref(info), True)
        windll.user32.ShowScrollBar(self.hwnd, win32con.SB_VERT, scrolling)
        info = SCROLLINFO(ctypes.sizeof(SCROLLINFO), 0x17, 0, width - 1, client_w, self.hscroll, 0)
        windll.user32.SetScrollInfo(self.hwnd, win32con.SB_HORZ, ctypes.byref(info), True)
        windll.user32.ShowScrollBar(self.hwnd, win32con.SB_HORZ, h_scrolling)
        w_px = min(client_w + bar + nc_w, right - left)
        h_px = view_h + pinned_h + nc_h + (hbar_h if h_scrolling else 0)
        x0, y0, _, _ = win32gui.GetWindowRect(self.hwnd)
        x0 = max(left, min(x0, right - w_px))
        y0 = max(top, min(y0, bottom - h_px))
        win32gui.SetWindowPos(self.hwnd, 0, x0, y0, w_px, h_px, win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE)
        win32gui.InvalidateRect(self.hwnd, None, True)
        win32gui.InvalidateRect(self.pane, None, True)

    def scroll_to(self, pos):
        pos = max(0, min(pos, self.content_h - self.view_h))
        if pos != self.scroll:
            self.scroll = pos
            self.place()

    def hscroll_to(self, pos):
        pos = max(0, min(pos, self.content_w - self.view_w))
        if pos != self.hscroll:
            self.hscroll = pos
            self.place()

    def on_hscroll(self, hwnd, msg, wparam, lparam):
        code = win32api.LOWORD(wparam)
        line = scale(20)
        target = {win32con.SB_LINELEFT: self.hscroll - line, win32con.SB_LINERIGHT: self.hscroll + line,
                  win32con.SB_PAGELEFT: self.hscroll - self.view_w, win32con.SB_PAGERIGHT: self.hscroll + self.view_w,
                  win32con.SB_LEFT: 0, win32con.SB_RIGHT: self.content_w,
                  win32con.SB_THUMBTRACK: win32api.HIWORD(wparam),
                  win32con.SB_THUMBPOSITION: win32api.HIWORD(wparam)}.get(code)
        if target is not None:
            self.hscroll_to(target)
        return 0

    def on_hwheel(self, hwnd, msg, wparam, lparam):
        delta = ctypes.c_short(win32api.HIWORD(wparam)).value
        self.hscroll_to(self.hscroll + delta * scale(60) // 120)
        return 0

    def on_vscroll(self, hwnd, msg, wparam, lparam):
        code = win32api.LOWORD(wparam)
        line = scale(20)
        target = {win32con.SB_LINEUP: self.scroll - line, win32con.SB_LINEDOWN: self.scroll + line,
                  win32con.SB_PAGEUP: self.scroll - self.view_h, win32con.SB_PAGEDOWN: self.scroll + self.view_h,
                  win32con.SB_TOP: 0, win32con.SB_BOTTOM: self.content_h,
                  win32con.SB_THUMBTRACK: win32api.HIWORD(wparam),
                  win32con.SB_THUMBPOSITION: win32api.HIWORD(wparam)}.get(code)
        if target is not None:
            self.scroll_to(target)
        return 0

    def on_wheel(self, hwnd, msg, wparam, lparam):
        delta = ctypes.c_short(win32api.HIWORD(wparam)).value
        self.scroll_to(self.scroll - delta * scale(60) // 120)
        return 0

    def on_focus_change(self, ctrl):
        """Tab으로 스크롤 영역 밖 컨트롤에 가면 보이게 내린다."""
        if not self.view_h or win32gui.GetParent(ctrl) != self.pane:
            return
        l, t, r, b = win32gui.GetWindowRect(ctrl)
        left_px, top_px = win32gui.ScreenToClient(self.pane, (l, t))
        right_px, bottom_px = win32gui.ScreenToClient(self.pane, (r, b))
        if left_px < 0:
            self.hscroll_to(self.hscroll + left_px - scale(8))
        elif right_px > self.view_w:
            self.hscroll_to(self.hscroll + right_px - self.view_w + scale(8))
        if top_px < 0:
            self.scroll_to(self.scroll + top_px - scale(8))
        elif bottom_px > self.view_h:
            self.scroll_to(self.scroll + bottom_px - self.view_h + scale(8))

    @staticmethod
    def language_label(language):
        return {"auto": tr("auto"), "en": "English", "ko": "한국어"}[language]

    def lowmem_text(self):
        have = total_memory_gb()
        key = config["model"]
        if have and have < MODELS[key]["mem_gb"] + 2:
            return tr("low_mem", have=have, model=tr("name_" + key))
        return ""

    def status_text(self, key, status, percent):
        name = tr("name_" + key)
        if _moving.is_set():
            return tr("set_moving"), "status"
        if status == "busy":
            return tr("s_busy", model=name, percent=percent, size=model_size(key)), "status"
        if status == "have":
            return tr("s_ready", model=name), "ok"
        if status == "unread":
            return tr("s_fail_read", model=name), "warn"
        if status == "failed":
            kind, detail = _download_error.get(key, ("net", ""))
            text = disk_text("s_fail_disk") if kind == "disk" else "s_fail_" + kind
            return tr(text, model=name, error=detail, size=model_size(key)), "warn"
        if status == "damaged":
            return tr("s_damaged", model=name), "warn"
        return tr("s_missing", model=name), "status"

    def enable(self, button, on):
        if not on and win32gui.GetFocus() == button:  # 초점이 있는 단추를 잠그면 키보드가 아무 데도 안 간다
            win32gui.SetFocus(self.hwnd)
        win32gui.EnableWindow(button, on)

    def set_text(self, hwnd, text):
        if win32gui.GetWindowText(hwnd) != text:
            win32gui.SetWindowText(hwnd, text)

    def refresh(self):
        key = config["model"]
        states = {k: model_status(k, read=k == key) for k in MODELS}  # 고른 모델만 열어 본다
        for k, (st, percent) in states.items():
            win32gui.SendMessage(self.radio[k], win32con.BM_SETCHECK, int(key == k), 0)
            state = tr("st_busy", percent=percent) if st == "busy" else tr("st_" + st)
            self.set_text(self.radio[k], tr("model_line", name=tr("name_" + k), speed=tr("speed_" + k),
                                            quality=tr("q_" + k), size=model_size(k), state=state))
        status, percent = states[key]
        text, tone = self.status_text(key, status, percent)
        downloading = next(iter(list(_downloading)), None)
        done = _downloading.get(downloading, 0)
        if downloading not in (None, key):  # 고르지 않은 모델을 받는 중
            text, tone = self.status_text(downloading, "busy", done)
        self.colors[self.status] = tone
        self.set_text(self.status, text)
        self.cancel_shown = downloading is not None
        if self.cancel_shown:
            self.set_text(self.get, tr("b_cancelling" if _cancel.is_set() else "b_cancel"))
        elif status in ("failed", "unread", "damaged"):
            self.set_text(self.get, tr("b_retry"))
        else:
            self.set_text(self.get, tr("b_get", size=model_size(key)))
        enabled = not _cancel.is_set() if self.cancel_shown else not _moving.is_set() and status != "have"
        self.enable(self.get, enabled)
        win32gui.SendMessage(self.progress, 0x0402, done, 0)  # PBM_SETPOS
        hotkey = config.get("hotkey")
        key_name = hotkey_text(hotkey) if hotkey else ""
        working = self.tray.hotkey_on
        particle = "을" if key_name[-1:] in "LMNR013678" else "를"  # 읽었을 때 받침으로 끝나는 글자와 숫자
        self.set_text(self.how2, tr("how2_key" if working else "how2", keys=key_name, particle=particle))
        if self.waiting:  # 단축키 줄이 안내로 바뀌고 단추는 "취소"가 된다
            line, tone, button = tr(self.waiting), "status" if self.waiting == "hk_press" else "warn", "b_cancel"
        else:
            line = tr(("hk_set" if working else "hk_off") if hotkey else "hk_unset", keys=key_name)
            tone, button = "warn" if hotkey and not working else "status", "hk_change" if hotkey else "hk_choose"
        self.colors[self.hotkey] = tone
        self.set_text(self.hotkey, line)
        self.set_text(self.choose, tr(button))
        self.set_text(self.lowmem, self.lowmem_text())
        self.set_text(self.advanced, tr("adv_hide" if SettingsWindow.expanded else "adv_show"))
        self.set_text(self.folder, models_dir())
        moving = _moving.is_set()
        self.enable(self.reset, bool(config.get("model_dir")) and not moving)
        self.enable(self.change, not moving)
        checked = int(autostart_enabled())
        if win32gui.SendMessage(self.auto, win32con.BM_GETCHECK, 0, 0) != checked:
            win32gui.SendMessage(self.auto, win32con.BM_SETCHECK, checked, 0)
        win32gui.SendMessage(self.trim, win32con.BM_SETCHECK, int("trim" in config), 0)
        win32gui.SendMessage(self.lang, win32con.CB_SETCURSEL, list(LANGUAGE_IDS.values()).index(config["language"]), 0)
        hidden = self.visible_rows(status)
        layout = (tuple(sorted(hidden)), self.cancel_shown, win32gui.GetWindowText(self.lowmem), bool(hotkey),
                  self.waiting, line, "".join(c for c in text if not c.isdigit()))  # 퍼센트만 바뀌면 다시 놓지 않는다
        if layout != self.layout_key:
            self.layout_key = layout
            self.place(hidden, self.cancel_shown)

    def on_notify(self, hwnd, msg, wparam, lparam):
        notice = NMCUSTOMDRAW.from_address(lparam)
        # NM_CUSTOMDRAW의 그리기 전(CDDS_PREPAINT)만 받는다
        if notice.code != -12 or notice.stage != 1 or notice.hwndFrom not in self.checks:
            return 0
        control, radio = notice.hwndFrom, self.checks[notice.hwndFrom]
        uxtheme = ctypes.WinDLL("uxtheme")
        uxtheme.OpenThemeData.restype = wintypes.HANDLE
        theme = uxtheme.OpenThemeData(wintypes.HWND(control), "BUTTON")
        if not theme:
            return 0  # Windows가 그린다
        size = wintypes.SIZE()
        uxtheme.GetThemePartSize(wintypes.HANDLE(theme), wintypes.HDC(notice.hdc), 2 if radio else 3, 1, None,
                                 2, ctypes.byref(size))  # TS_DRAW
        old = win32gui.SelectObject(notice.hdc, win32gui.SendMessage(control, win32con.WM_GETFONT, 0, 0))
        x = win32gui.ScreenToClient(self.pane, win32gui.GetWindowRect(control)[:2])[0] + self.hscroll
        x96 = round(x * 96 / dpi())
        try:
            draw_check(notice.hdc, (notice.rc.left, notice.rc.top, notice.rc.right, notice.rc.bottom), theme,
                       size.cx, scale(x96 + CHECK_INDENT) - scale(x96), win32gui.GetWindowText(control), radio,
                       win32gui.SendMessage(control, win32con.BM_GETCHECK, 0, 0), notice.state,
                       notice.state & 0x10 and not win32gui.SendMessage(control, 0x0129, 0, 0) & 1)  # 초점 표시를 감춘 때는 뺀다
        finally:
            win32gui.SelectObject(notice.hdc, old)
            uxtheme.CloseThemeData(wintypes.HANDLE(theme))
        return 4  # CDRF_SKIPDEFAULT

    def on_color(self, hwnd, msg, wparam, lparam):
        tone = self.colors.get(lparam)
        result = win32gui.DefWindowProc(hwnd, msg, wparam, lparam)
        if tone:
            color = {"gray": win32api.GetSysColor(win32con.COLOR_GRAYTEXT), "ok": 0x00336B1E,  # BGR, 진한 초록
                     "warn": 0x002020B0, "status": win32api.GetSysColor(win32con.COLOR_WINDOWTEXT)}[tone]
            win32gui.SetTextColor(wparam, color)
            win32gui.SetBkColor(wparam, win32api.GetSysColor(win32con.COLOR_BTNFACE))
            return win32gui.GetSysColorBrush(win32con.COLOR_BTNFACE)
        return result

    def say(self, text, tone="ok"):
        SettingsWindow.last_note = text
        SettingsWindow.last_tone = tone
        self.colors[self.note] = tone
        if win32gui.IsWindow(self.hwnd):
            if win32gui.GetWindowText(self.note) != text:
                win32gui.SetWindowText(self.note, text)
            win32gui.InvalidateRect(self.note, None, True)

    def message(self, text, buttons=win32con.MB_OK | win32con.MB_ICONINFORMATION):
        return win32gui.MessageBox(self.hwnd, text, tr("set_title"), buttons)

    def again(self, row, when):
        """그 줄의 단추가 방금 일했는지. 일하면 그 자리에 다른 단추가 오므로, 바로 이어진 누름은 버린다."""
        return bool(self.clicked) and self.clicked[0] == row and (
            when - self.clicked[1] & 0xFFFFFFFF <= windll.user32.GetDoubleClickTime())

    def on_command(self, hwnd, msg, wparam, lparam):
        cid, code = win32api.LOWORD(wparam), win32api.HIWORD(wparam)
        row = {self.ID_HOTKEY: "hotkey", self.ID_NO_HOTKEY: "hotkey", self.ID_GET: "action",
               self.ID_LITE: "model", self.ID_GENERAL: "model"}.get(cid)
        if row:
            self.clicked = row, windll.user32.GetMessageTime()
        if cid in (self.ID_LITE, self.ID_GENERAL):
            if self.saved(self.tray.set_model, "lite" if cid == self.ID_LITE else "general"):
                self.say(tr("n_model"))
        elif cid == self.ID_GET:
            if not self.cancel_shown:
                self.start_download()
            elif _downloading:
                _cancel.set()
                with suppress(AttributeError, OSError):  # 연결하는 중이거나 이미 닫혔으면 닫을 것이 없다
                    socket.close(_cancel.response.fp.raw._sock.detach())
        elif cid == self.ID_ADVANCED:
            SettingsWindow.expanded = not SettingsWindow.expanded
        elif cid == self.ID_HOTKEY:
            if self.waiting:
                self.stop_waiting()
            else:
                # 창이 직접 초점을 받는다. 창이 초점을 잃으면 on_killfocus가 취소한다.
                win32gui.SetFocus(self.hwnd)
                self.waiting = "hk_press"
        elif cid == self.ID_NO_HOTKEY:
            if self.saved(self.tray.set_hotkey, None):
                self.say(tr("n_language"))
            self.refresh()
            win32gui.SetFocus(self.choose)
        elif cid == self.ID_CHANGE:
            self.change_folder()
        elif cid == self.ID_DEFAULT:
            self.change_folder(default=True)
        elif cid == self.ID_OPEN:
            folder = models_dir()
            try:
                os.makedirs(folder, exist_ok=True)
                os.startfile(folder)
            except OSError as e:
                log(traceback.format_exc())
                self.tray.set_tip(idle_tip(), balloon=tr("error", error=short_error(e)), error=True)
        elif cid == self.ID_AUTO:
            on = bool(win32gui.SendMessage(self.auto, win32con.BM_GETCHECK, 0, 0))
            try:
                set_autostart(on)
            except Exception as e:
                log(traceback.format_exc())
                self.message(tr("set_autostart_fail", error=e), win32con.MB_OK | win32con.MB_ICONWARNING)
            else:
                self.say(tr("n_auto"))
        elif cid == self.ID_TRIM:
            if self.saved(self.tray.set_trim, bool(win32gui.SendMessage(self.trim, win32con.BM_GETCHECK, 0, 0))):
                self.say(tr("n_model"))
        elif cid == self.ID_LANG and code == win32con.CBN_SELCHANGE:
            index = win32gui.SendMessage(self.lang, win32con.CB_GETCURSEL, 0, 0)
            if not self.saved(self.tray.set_language, list(LANGUAGE_IDS.values())[index]):
                self.refresh()
                return 0
            SettingsWindow.last_note = tr("n_language")
            SettingsWindow.last_tone = "ok"
            win32gui.DestroyWindow(self.hwnd)
            SettingsWindow.current = SettingsWindow(self.tray)
            return 0
        elif cid == self.ID_CLOSE:
            win32gui.DestroyWindow(self.hwnd)
            return 0
        self.refresh()
        return 0

    def take_message(self, msg):
        """메시지 루프가 먼저 묻는다. True면 다 쓴 누름이라 Tab 이동이나 버튼으로 보내지 않는다."""
        key = msg.message == win32con.WM_KEYDOWN and msg.wParam in (win32con.VK_RETURN, win32con.VK_SPACE)
        if key and msg.lParam & 1 << 30:  # 누르고 있어 되풀이된 것. 엔터는 올 때마다 단추를 눌러 막 시작한 받기를 취소한다.
            return True
        if key or msg.message in (win32con.WM_LBUTTONDOWN, win32con.WM_LBUTTONDBLCLK):
            row = {self.choose: "hotkey", self.clear: "hotkey", self.get: "action",
                   **{radio: "model" for radio in self.radio.values()}}.get(msg.hWnd)
            if row and self.again(row, msg.time):
                return True
        if not self.waiting:
            # 코드가 초점을 옮긴 "정하기"는 창이 대화 상자가 아니라서 엔터를 못 받는다
            if key and msg.wParam == win32con.VK_RETURN and msg.hWnd == self.choose:
                win32gui.PostMessage(self.choose, win32con.BM_CLICK, 0, 0)
                return True
            return False
        if msg.message in (win32con.WM_LBUTTONDOWN, win32con.WM_RBUTTONDOWN, win32con.WM_MBUTTONDOWN,
                           win32con.WM_NCLBUTTONDOWN, win32con.WM_NCRBUTTONDOWN):
            # "취소" 단추를 왼쪽으로 누른 것은 on_command가 맡는다. 여기서 끝내면 그 클릭이 다시 기다리게 한다.
            # 단추를 막 누른 뒤의 왼쪽 누름은 더블클릭의 두 번째라 끝내지 않는다.
            if msg.message != win32con.WM_LBUTTONDOWN or msg.hWnd != self.choose and not self.again("hotkey", msg.time):
                self.stop_waiting()
            return False
        if not win32con.WM_KEYFIRST <= msg.message <= win32con.WM_KEYLAST:
            return False
        # 누르고 있어 되풀이된 키(30번 비트)는 보지 않는다. 엔터로 "정하기"를 눌렀을 때 그 엔터가 바로 들어온다.
        if msg.message in (win32con.WM_KEYDOWN, win32con.WM_SYSKEYDOWN) and not msg.lParam & 1 << 30:
            vk = msg.wParam
            if vk == win32con.VK_PROCESSKEY:  # 한글 입력기가 먼저 가져간 키
                vk = windll.imm32.ImmGetVirtualKey(msg.hWnd)
            self.on_key(vk)
        return True

    def on_key(self, vk):
        if vk in (win32con.VK_CONTROL, win32con.VK_MENU, win32con.VK_SHIFT, win32con.VK_LWIN, win32con.VK_RWIN):
            return
        mods = sum(bit for bit, key, _ in HOTKEY_MODS if win32api.GetKeyState(key) < 0)
        if vk == win32con.VK_ESCAPE and not mods:
            self.stop_waiting()
            return
        if win32api.GetKeyState(win32con.VK_LWIN) < 0 or win32api.GetKeyState(win32con.VK_RWIN) < 0:
            problem = "hk_win"
        else:
            problem = hotkey_problem(mods, vk) or ("hk_typing" if types_text(mods, vk) else None)
        if not problem:
            try:
                if self.saved(self.tray.set_hotkey, mods << 8 | vk):
                    self.say(tr("n_language"))
                self.stop_waiting()
                return
            except HotkeyTaken:
                problem = "hk_taken"
        self.waiting = problem
        self.refresh()

    def stop_waiting(self):
        self.waiting = None
        self.refresh()
        win32gui.SetFocus(self.choose)

    def on_killfocus(self, hwnd, msg, wparam, lparam):
        if self.waiting and wparam != self.choose:  # "취소"를 누르는 중이면 on_command가 끝낸다
            self.waiting = None
            self.refresh()
        return 0

    def on_activate(self, hwnd, msg, wparam, lparam):
        # 초점이 "취소" 단추에 있을 때 다른 창으로 가면 on_killfocus가 오지 않는다
        if self.waiting and win32api.LOWORD(wparam) == win32con.WA_INACTIVE:
            self.waiting = None
            self.refresh()
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)

    def saved(self, func, *args):
        """설정 저장. 실패하면 알리고 False(설정 파일과 실행 중 값 모두 이전 그대로, refresh가 화면을 되돌림)."""
        try:
            func(*args)
            return True
        except OSError as e:
            log(traceback.format_exc())
            self.say(tr("save_fail_short", error=short_error(e)), "warn")
            self.message(tr("save_fail", error=short_error(e)), win32con.MB_OK | win32con.MB_ICONWARNING)
            return False

    def start_download(self):
        key = config["model"]
        global _job
        if _downloading or not _busy.acquire(blocking=False):
            self.message(busy_text())
            return
        _job = "set_busy_dl"
        _cancel.clear()
        _downloading[key] = 0  # 스레드가 시작되기 전에도 화면이 바로 "받는 중"이 되게

        def work():
            try:
                self.tray.download_job(key)
            finally:
                _downloading.pop(key, None)
                _busy.release()
        threading.Thread(target=work, daemon=True).start()

    def change_folder(self, default=False):
        if _downloading or _moving.is_set():
            self.message(tr("set_busy_folder"))
            return
        old = models_dir()
        if default:
            new = None
            note = tr("set_reset_note", old=DEFAULT_MODELS_DIR)
        else:
            pidl, _, _ = shell.SHBrowseForFolder(self.hwnd, None, tr("set_pick"),
                                                shellcon.BIF_RETURNONLYFSDIRS | 0x40)
            if pidl is None:
                return
            new = os.path.normpath(shell.SHGetPathFromIDListW(pidl))
            if os.path.normcase(new) == os.path.normcase(old):
                return
            if not writable_dir(new):
                self.message(tr("set_bad_folder"), win32con.MB_OK | win32con.MB_ICONWARNING)
                return
            note = tr("set_move_note", old=old, size=model_size(config["model"]))
        if self.message(note, win32con.MB_YESNO | win32con.MB_ICONQUESTION) != win32con.IDYES:
            return
        target = new or DEFAULT_MODELS_DIR
        _moving.set()
        self.say(tr("set_moving"))

        def fail(error):
            _moving.clear()
            error = str(error).strip()
            if error and not error.endswith((".", "다")):
                error += "."
            text = tr("set_move_fail", error=error)
            self.say(text.replace("\n", " "), "warn")
            self.tray.set_tip(tr("tip"), balloon=text, error=True)

        def work():
            global _job
            # 1) 새 폴더에 복사 2) 설정 저장 3) 옛 파일 정리. 어느 단계에서 실패해도 옛 폴더와 설정은 그대로다.
            with _busy:
                _job = "set_moving"
                try:
                    unload_session()
                    with _download_lock:  # 시작할 때의 임시 파일 치우기와 겹치지 않게
                        plan = move_models(old, target)
                except Exception as e:
                    log(traceback.format_exc())
                    return fail(e if isinstance(e, MoveError) else short_error(e))
                try:
                    self.tray.set_model_dir(new)
                except OSError as e:
                    log(traceback.format_exc())
                    undo_move(plan)
                    return fail(short_error(e))
                finish_move(plan)
            _moving.clear()
            self.say(tr("n_folder"))
        threading.Thread(target=work, daemon=True).start()

    def on_timer(self, hwnd, msg, wparam, lparam):
        self.refresh()
        return 0

    def on_close(self, hwnd, msg, wparam, lparam):
        win32gui.DestroyWindow(hwnd)
        return 0

    def on_destroy(self, hwnd, msg, wparam, lparam):
        windll.user32.KillTimer(hwnd, self.TIMER)
        self.waiting = None
        return 0

    def on_ncdestroy(self, hwnd, msg, wparam, lparam):
        SettingsWindow.windows.pop(hwnd, None)
        SettingsWindow.panes.pop(self.pane, None)
        windll.gdi32.DeleteObject(int(self.font))
        windll.gdi32.DeleteObject(int(self.bold))
        windll.gdi32.DeleteObject(int(self.small))
        for icon in self.icons:
            if icon:
                win32gui.DestroyIcon(icon)
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)


def removing():
    return _busy.locked() and _job == "busy_run"


def idle_tip():
    """설정을 바꾼 뒤 아이콘에 올릴 설명 글. 누끼를 따는 중이면 None(지금 글을 둔다)."""
    return None if removing() else tr("tip")


def busy_text():
    """지금 하고 있는 일의 안내. 배경을 지우려고 모델부터 받는 중이면 받는 중이라고 한다."""
    return tr("set_busy_dl" if _downloading else _job)


def writable_dir(path):
    try:
        os.makedirs(path, exist_ok=True)
        with tempfile.TemporaryFile(dir=path):
            pass
        return True
    except OSError:
        return False


def icon_file():
    if os.path.exists(ICON):
        return ICON
    icon = os.path.join(DATA, "clipnukki.ico")
    if not os.path.exists(icon):
        make_icon(icon)
    return icon


class HotkeyTaken(Exception):
    pass


class Tray:
    ICON_TIMER, HELD_TIMER = 1, 2
    hotkey_id = 1
    hotkey_on = False  # 설정에 적힌 단축키가 지금 등록돼 있는지
    hotkey_notice = False
    hotkey_held = False  # 정하면서 누른 키를 아직 안 뗐다
    state = "idle"  # 아이콘 모양: 'idle', 'work', 'done', 'fail'
    done_timer = None
    icons = None  # 모양마다 한 번 만든 아이콘 핸들. 끝낼 때 지운다

    def __init__(self):
        self.balloon_settings = False
        self.tip = tr("tip")
        self.tip_lock = threading.RLock()  # 끝난 작업의 문구가 뒤늦게 다시 올라가지 않게 글 고르기와 올리기를 묶는다
        wc = win32gui.WNDCLASS()
        wc.hInstance = win32api.GetModuleHandle(None)
        wc.lpszClassName = "ClipNukkiTray"
        wc.lpfnWndProc = {
            WM_TRAY: self.on_tray,
            win32gui.RegisterWindowMessage("TaskbarCreated"): self.on_taskbar,
            win32con.WM_TIMER: self.on_timer,
            win32con.WM_COMMAND: self.on_command,
            win32con.WM_HOTKEY: self.on_hotkey,
            WM_CLIPBOARDUPDATE: self.on_clipboard,
            win32con.WM_DESTROY: self.on_destroy,
        }
        win32gui.RegisterClass(wc)
        self.hwnd = win32gui.CreateWindow(wc.lpszClassName, APP, 0, 0, 0, 0, 0, 0, 0, wc.hInstance, None)
        self.hicon = self.state_icon("idle")
        if not windll.user32.AddClipboardFormatListener(self.hwnd):
            log("could not watch the clipboard")  # 그래도 메뉴를 열거나 되돌릴 때 번호를 견주므로 새 복사를 덮지는 않는다
        if "hotkey" in config:
            self.hotkey_on = self.register_hotkey(self.hotkey_id, config["hotkey"])
            self.hotkey_notice = not self.hotkey_on
        self.show_icon()

    def prepare_models(self):
        """남은 임시 파일을 치운 뒤, 쓸 모델이 없으면 알린다. 모델 폴더가 끊긴 네트워크면 오래 걸려 따로 돌린다."""
        with _download_lock:
            clean_leftovers()
            key = config["model"]
            if not os.path.exists(model_path(key)) and not _busy.locked():  # 벌써 쓰기 시작했으면 알릴 필요가 없다
                self.set_tip(None, balloon=tr("welcome", model=tr(key), size=model_size(key)), settings=True)

    def show_icon(self):
        """아이콘을 올린다. 못 올렸으면(로그인 직후 탐색기가 바쁠 때 등) 5초 뒤에 다시 한다."""
        # 올리기가 시간 초과로 실패해도 실제로는 올라가 있을 수 있어, 고치기가 되면 이미 있는 것으로 본다
        if self.set_tip(None, add=True) or self.set_tip(None):
            windll.user32.KillTimer(self.hwnd, self.ICON_TIMER)
            if self.hotkey_notice:  # 켤 때 단축키를 등록하지 못했다. 아이콘이 있어야 알림이 떠서 여기서 한 번 알린다
                self.hotkey_notice = False
                self.set_tip(None, balloon=tr("hk_start", keys=hotkey_text(config["hotkey"])), settings=True)
        else:
            windll.user32.SetTimer(self.hwnd, self.ICON_TIMER, 5000, None)

    def on_timer(self, hwnd, msg, wparam, lparam):
        if wparam != self.HELD_TIMER:
            self.show_icon()
        elif not (self.hotkey_held and windll.user32.GetAsyncKeyState(config.get("hotkey", 0) & 0xFF) & 0x8000):
            self.hotkey_held = False
            windll.user32.KillTimer(hwnd, self.HELD_TIMER)
        return 0

    def set_tip(self, tip, add=False, balloon=None, error=False, settings=False):
        """아이콘의 글과 알림을 바꾼다. tip이 None이면 지금 글을 그대로 둔다. 됐으면 True."""
        flags = win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP
        with self.tip_lock:
            if tip is not None:
                self.tip = tip
            data = [self.hwnd, 0, flags, WM_TRAY, self.hicon, self.tip[:127]]
            if balloon:
                self.balloon_settings = settings  # 이 알림을 누르면 설정 창을 연다
                data[2] |= win32gui.NIF_INFO
                data += [balloon, 5000, tr("title"),
                         win32gui.NIIF_ERROR if error else win32gui.NIIF_INFO]
            try:
                win32gui.Shell_NotifyIcon(win32gui.NIM_ADD if add else win32gui.NIM_MODIFY, tuple(data))
                return True
            except pywintypes.error as e:
                # 탐색기가 다시 시작되는 중이면 실패할 수 있다. 알림만 놓치고 작업은 계속한다.
                log(f"tray update failed: {e!r}")
                return False

    def state_icon(self, state):
        if self.icons is None:
            self.icons = {}
        if not self.icons.get(state):
            self.icons[state] = load_icon(state, win32api.GetSystemMetrics(win32con.SM_CXSMICON))
        return self.icons[state] or self.icons.get("idle", 0)

    def set_state(self, state):
        """아이콘 모양을 바꿔 둔다. 화면에는 다음 set_tip이 올리고, 올리지 못해도 다시 올릴 때 이 모양이 나간다."""
        with self.tip_lock:
            if self.done_timer:
                self.done_timer.cancel()
                self.done_timer = None
            self.state = state
            self.hicon = self.state_icon(state)

    def show_result(self, state, **notice):
        """작업이 끝난 모양과 알림을 올린다. 완료 모양은 잠시 뒤에 되돌리고, 실패 모양은 남긴다."""
        self.set_state(state)
        shown = self.set_tip(tr("tip"), **notice)
        if state == "done":
            with self.tip_lock:
                timer = threading.Timer(DONE_SECONDS, lambda: self.end_done(timer))
                timer.daemon = True
                self.done_timer = timer
                timer.start()
        return shown

    def end_done(self, timer):
        with self.tip_lock:
            if self.done_timer is timer:  # 그 사이에 다음 작업이 시작됐으면 건드리지 않는다
                self.set_state("idle")
                self.set_tip(None)

    def run_job(self, background=False):
        """누끼를 딴다. _busy는 여기서 바로 잡는다. 스레드 안에서 잡으면 그 전에 "원본 다시 복사"가 끼어들 수 있다."""
        global _job
        if not _busy.acquire(blocking=False):
            # 누끼를 따려고 받는 중이면 끝나고 저절로 이어진다. 설정 창에서 시작한 받기는 다시 실행해야 한다.
            waiting = "busy_download_next" if _job == "busy_run" else "busy_download"
            self.set_tip(None, balloon=tr(waiting) if _downloading else busy_text())
            return
        _job = "busy_run"
        _cancel.clear()
        cancel_unload()
        if background:  # 메시지를 받는 스레드에서 불렀으면 나머지는 다른 스레드가 한다
            threading.Thread(target=self.job, daemon=True).start()
        else:
            self.job()

    def job(self):
        """run_job이 잡은 _busy를 끝나면 푼다."""
        told = False

        def progress(s):
            nonlocal told
            balloon = None
            if _downloading and not told:  # 몇 분 걸릴 수 있는 내려받기는 시작할 때 한 번 알림으로 알린다
                told = True
                key = next(iter(_downloading))
                balloon = tr("download_started", model=tr("name_" + key), size=model_size(key))
            self.set_tip(tr("title") + ": " + s, balloon=balloon, settings=True)

        try:
            self.set_state("work")
            self.set_tip(None)
            ok, msg = process_clipboard(self.hwnd, progress)
            log(msg)
            tip = ok and "original_tip" not in config and current_original()
            if self.show_result("done" if ok else "fail",
                                balloon=msg + (tr("original_tip") if tip else ""), error=not ok) and tip:
                try:
                    update_config(original_tip=True)
                except OSError as e:
                    log(f"could not save original_tip: {e!r}")  # 다음에 한 번 더 보일 뿐이다
        except DownloadCancelled:
            self.show_result("idle", balloon=tr("cancelled"))
        except DownloadError as e:
            log(traceback.format_exc())
            self.show_result("fail", balloon=str(e), error=True, settings=True)
        except Exception as e:
            log(traceback.format_exc())
            self.show_result("fail", balloon=tr("memory") if out_of_memory(e) else tr("error", error=e), error=True)
        finally:
            _busy.release()
            schedule_unload()

    def restore_original(self):
        if removing():  # 메뉴를 열어 둔 사이에 단축키로 시작했을 수 있다
            self.set_tip(None, balloon=busy_text())
            return
        try:
            ok, msg = copy_original(self.hwnd)
        except (RuntimeError, MemoryError, pywintypes.error) as e:
            log(traceback.format_exc())
            ok, msg = False, str(e) if isinstance(e, RuntimeError) else tr("original_failed")
        self.set_tip(None, balloon=msg, error=not ok)

    # set_*는 저장에 실패하면 OSError를 그대로 낸다(실행 중 설정도 바뀌지 않음). 부른 쪽이 안내한다.
    def set_model(self, key):
        if config["model"] == key:
            return
        update_config(model=key)
        note = "" if os.path.exists(model_path(key)) else tr("next_download", size=model_size(key))
        self.set_tip(idle_tip(), balloon=tr("quality", model=tr(key)) + note)

    def set_trim(self, on):
        update_config(trim=on or None)

    def set_model_dir(self, path):
        update_config(model_dir=path or None)
        self.set_tip(idle_tip())

    def download_job(self, key):
        try:
            download_model(key, lambda s: self.set_tip(tr("title") + ": " + s))
            self.set_tip(tr("tip"), balloon=tr("set_dl_done", model=tr(key)))
        except DownloadCancelled:
            self.set_tip(tr("tip"), balloon=tr("cancelled"))
        except Exception as e:
            log(traceback.format_exc())
            self.set_tip(tr("tip"), balloon=str(e) if isinstance(e, RuntimeError) else tr("error", error=e), error=True,
                         settings=True)

    def set_language(self, language):
        if config["language"] != language:
            update_config(language=language)
            self.set_tip(idle_tip())

    def register_hotkey(self, hotkey_id, value):
        ok = bool(windll.user32.RegisterHotKey(self.hwnd, hotkey_id, value >> 8 | 0x4000, value & 0xFF))  # MOD_NOREPEAT
        if not ok:
            log(f"could not register shortcut {hotkey_text(value)}")
        return ok

    def set_hotkey(self, value):
        """새 단축키를 먼저 등록해 보고, 저장까지 되면 전 것을 푼다. 등록이 안 되면 HotkeyTaken. None은 지우기."""
        if value and value == config.get("hotkey") and self.hotkey_on:
            return
        new_id = 3 - self.hotkey_id  # 전 단축키와 겹치지 않는 번호(1과 2를 번갈아 쓴다)
        # 누른 채로 등록하면 키 되풀이가 단축키로 들어오므로, 뗄 때까지는 듣지 않는다. 저장하는 사이에 뗄 수 있어 먼저 본다
        held = bool(value and windll.user32.GetAsyncKeyState(value & 0xFF) & 0x8000)
        if value and not self.register_hotkey(new_id, value):
            raise HotkeyTaken
        try:
            update_config(hotkey=value)
        except OSError:
            if value:
                windll.user32.UnregisterHotKey(self.hwnd, new_id)
            raise
        if self.hotkey_on:
            windll.user32.UnregisterHotKey(self.hwnd, self.hotkey_id)
        self.hotkey_id, self.hotkey_on = new_id, bool(value)
        self.hotkey_held = held
        if self.hotkey_held:
            windll.user32.SetTimer(self.hwnd, self.HELD_TIMER, 30, None)

    def on_clipboard(self, hwnd, msg, wparam, lparam):
        current_original()
        return 0

    def on_hotkey(self, hwnd, msg, wparam, lparam):
        window = SettingsWindow.current
        if window and window.waiting:  # 새 키를 기다리는데 지금 단축키를 눌렀다. 그대로 두겠다는 뜻이다
            window.stop_waiting()
            return 0
        if self.hotkey_held:
            return 0
        return self.on_tray(hwnd, msg, wparam, win32con.WM_LBUTTONDBLCLK)

    def try_save(self, func, *args):
        """트레이 메뉴에서 바꿀 때. 저장 실패는 알림으로 알린다."""
        try:
            func(*args)
        except OSError as e:
            log(traceback.format_exc())
            self.set_tip(idle_tip(), balloon=tr("save_fail", error=short_error(e)), error=True)

    def on_taskbar(self, hwnd, msg, wparam, lparam):
        self.show_icon()  # 탐색기가 다시 시작되면 아이콘이 사라져 다시 올린다
        return 0

    def on_tray(self, hwnd, msg, wparam, lparam):
        if lparam == win32con.WM_LBUTTONDBLCLK:
            self.run_job(background=True)
        elif lparam == NIN_BALLOONUSERCLICK:
            if self.state == "fail":  # 알림을 봤다
                self.set_state("idle")
                self.set_tip(None)
            if self.balloon_settings:
                SettingsWindow.show(self)
        elif lparam == win32con.WM_RBUTTONUP:
            menu = win32gui.CreatePopupMenu()
            running = removing()
            win32gui.AppendMenu(menu, win32con.MF_STRING | (win32con.MF_GRAYED if running else 0), ID_RUN,
                                tr("running" if running else "run"))
            win32gui.SetMenuDefaultItem(menu, ID_RUN, False)  # 더블클릭과 같은 일이라 굵게
            flag = win32con.MF_STRING | (0 if current_original() and not removing() else win32con.MF_GRAYED)
            win32gui.AppendMenu(menu, flag, ID_ORIGINAL, tr("original"))
            win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
            for key, mid in (("lite", ID_LITE), ("general", ID_GENERAL)):
                label = tr(key)
                if not os.path.exists(model_path(key)):
                    label = tr("download_label", model=label, size=model_size(key))
                flag = win32con.MF_STRING | (win32con.MF_CHECKED if config["model"] == key else 0)
                win32gui.AppendMenu(menu, flag, mid, label)
            win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
            languages = win32gui.CreatePopupMenu()
            for mid, language in LANGUAGE_IDS.items():
                label = {"auto": tr("auto"), "en": "English", "ko": "한국어"}[language]
                flag = win32con.MF_STRING | (win32con.MF_CHECKED if config["language"] == language else 0)
                win32gui.AppendMenu(languages, flag, mid, label)
            win32gui.AppendMenu(menu, win32con.MF_POPUP, languages, tr("language"))
            win32gui.AppendMenu(menu, win32con.MF_STRING, ID_SETTINGS, tr("settings"))
            win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
            win32gui.AppendMenu(menu, win32con.MF_STRING, ID_QUIT, tr("quit_running" if running else "quit"))
            try:
                pos = win32gui.GetCursorPos()
                # 앞으로 못 나와도 메뉴는 띄운다. 예외로 메뉴까지 건너뛰면 설정과 종료를 열 수 없다.
                if not to_front(self.hwnd):
                    log("tray menu: foreground refused, menu shown anyway")
                win32gui.TrackPopupMenu(menu, win32con.TPM_LEFTALIGN, pos[0], pos[1], 0, self.hwnd, None)
                win32gui.PostMessage(self.hwnd, win32con.WM_NULL, 0, 0)
            finally:
                win32gui.DestroyMenu(menu)
        return True

    def on_command(self, hwnd, msg, wparam, lparam):
        cmd = win32api.LOWORD(wparam)
        if cmd == ID_RUN:
            self.run_job(background=True)
        elif cmd == ID_ORIGINAL:
            self.restore_original()
        elif cmd == ID_LITE:
            self.try_save(self.set_model, "lite")
        elif cmd == ID_GENERAL:
            self.try_save(self.set_model, "general")
        elif cmd in LANGUAGE_IDS:
            self.try_save(self.set_language, LANGUAGE_IDS[cmd])
        elif cmd == ID_SETTINGS:
            SettingsWindow.show(self)
        elif cmd == ID_QUIT:
            win32gui.DestroyWindow(self.hwnd)
        return 0

    def on_destroy(self, hwnd, msg, wparam, lparam):
        if self.hotkey_on:
            windll.user32.UnregisterHotKey(self.hwnd, self.hotkey_id)
        windll.user32.RemoveClipboardFormatListener(self.hwnd)
        try:
            win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (self.hwnd, 0))
        except pywintypes.error as e:
            log(f"tray remove failed: {e!r}")  # 아이콘을 못 지워도 종료는 해야 한다
        with self.tip_lock:
            if self.done_timer:
                self.done_timer.cancel()
                self.done_timer = None
            for icon in (self.icons or {}).values():
                windll.user32.DestroyIcon(icon)
            self.icons = None
        win32gui.PostQuitMessage(0)
        return 0


def main():
    name = "ClipNukkiSingleInstance" if PERSONAL_DIR else "ClipNukki.Tray.SingleInstance"
    mutex = win32event.CreateMutex(None, False, name)
    if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
        win32gui.MessageBox(0, tr("already_running"), tr("title"),
                            win32con.MB_OK | win32con.MB_ICONINFORMATION | win32con.MB_SETFOREGROUND)
        return
    windll.user32.SetProcessDPIAware()
    first_run = not os.path.exists(CONFIG)
    repair_autostart()
    tray = Tray()
    threading.Thread(target=tray.prepare_models, daemon=True).start()
    log("tray started")
    if first_run:
        # 처음 실행이면 준비 상태와 쓰는 법이 보이게 설정 창을 한 번 연다. 다음부터는 열지 않는다.
        try:
            save_config(config)
        except OSError as e:
            log(f"could not save first config: {e!r}")
        SettingsWindow.show(tray)
    user32 = windll.user32
    msg = wintypes.MSG()
    while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
        current = SettingsWindow.current
        if current and user32.IsWindow(current.hwnd) and current.take_message(msg):
            continue
        if current and user32.IsWindow(current.hwnd) and user32.IsDialogMessageW(current.hwnd, ctypes.byref(msg)):
            if msg.message == win32con.WM_KEYDOWN and msg.wParam == win32con.VK_TAB:
                current.on_focus_change(user32.GetFocus())
            continue
        user32.TranslateMessage(ctypes.byref(msg))
        user32.DispatchMessageW(ctypes.byref(msg))
    del mutex


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--once":
        hwnd = win32gui.CreateWindow("STATIC", APP, 0, 0, 0, 0, 0, 0, 0, 0, None)
        try:
            ok, msg = process_clipboard(hwnd, print)
        except Exception as e:
            log(traceback.format_exc())
            ok, msg = False, tr("error", error=e)
        finally:
            win32gui.DestroyWindow(hwnd)
        log(msg)
        print(msg)
        sys.exit(0 if ok else 1)
    else:
        main()
