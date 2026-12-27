#!D:\APP\Python\Python313\pythonw.exe
"""Launch duplicate_finder.py directly, without a .bat and without a console window.

Double-clicking this file is handled by Windows' pyw.exe (no black console),
and we always spawn the known-good system Python so cv2 / numpy / tkinter exist.
"""
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(HERE, "duplicate_finder.py")
PYW = r"D:\APP\Python\Python313\pythonw.exe"

if not os.path.isfile(PYW):
    candidate = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    PYW = candidate if os.path.isfile(candidate) else sys.executable

# CREATE_NO_WINDOW: belt and braces in case a console interpreter is used.
subprocess.Popen([PYW, SCRIPT], cwd=HERE, creationflags=0x08000000)
