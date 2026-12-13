"""exe에 함께 묶이는 Python과 패키지의 라이선스 원문을 한 파일로 모은다(build.ps1이 부른다)."""
import importlib.metadata as metadata
import os
import re
import sys

NAMES = ("LICENSE", "LICENCE", "COPYING", "NOTICE", "THIRDPARTYNOTICES")
SKIP = ("setuptools", "pip", "pyinstaller", "pyinstaller-hooks-contrib", "altgraph", "pefile", "pywin32-ctypes")


def required(name, seen):
    """name과 그 실행 의존성. 설치되지 않은 것(다른 환경용)은 건너뛴다."""
    key = re.sub(r"[-_.]+", "-", name).lower()
    if key in seen or key in SKIP:
        return
    try:
        dist = metadata.distribution(key)
    except metadata.PackageNotFoundError:
        return
    seen[key] = dist
    for line in dist.requires or []:
        if "extra ==" not in line:
            required(re.match(r"[A-Za-z0-9._-]+", line).group(), seen)


def texts(dist):
    for file in sorted(dist.files or [], key=str):
        stem = os.path.basename(str(file)).upper().split(".")[0]
        if stem.startswith(NAMES) and not str(file).endswith((".py", ".pyc")):
            yield str(file).replace("\\", "/"), dist.locate_file(file).read_text(encoding="utf-8", errors="replace")


def main(output):
    here = os.path.dirname(os.path.abspath(__file__))
    seen = {}
    with open(os.path.join(here, "requirements-build.txt"), encoding="utf-8") as f:
        for line in f:
            if line.strip():
                required(line.split("==")[0].strip(), seen)
    with open(os.path.join(sys.base_prefix, "LICENSE.txt"), encoding="utf-8", errors="replace") as f:
        parts = [f"Python {sys.version.split()[0]} (with OpenSSL, libffi and other bundled components)\n\n{f.read()}"]
    for key, dist in sorted(seen.items()):
        found = list(texts(dist))
        if not found:
            sys.exit(f"no license file found for {key}")
        parts += [f"{key} {dist.version}: {name}\n\n{text}" for name, text in found]
    bootloader = list(texts(metadata.distribution("pyinstaller")))  # exe 실행부: GPL과 배포 예외 원문
    if not bootloader:
        sys.exit("no license file found for pyinstaller")
    parts += [f"PyInstaller bootloader: {name}\n\n{text}" for name, text in bootloader]
    os.makedirs(os.path.dirname(output), exist_ok=True)
    with open(output, "w", encoding="utf-8") as f:
        f.write(("\n\n" + "=" * 78 + "\n\n").join(parts) + "\n")
    print(f"{output}: {', '.join(sorted(seen))}")


if __name__ == "__main__":
    main(sys.argv[1])
