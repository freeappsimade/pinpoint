#!/bin/sh
# Builds the zip to share: dist/f500-jobs-<version>.zip
# Only the files listed below go in. Your data (data/), the Python environment (.venv) and your
# config/settings.json are never included, and the finished zip is checked for them.
set -e
cd "$(dirname "$0")"
PY=.venv/bin/python; [ -x "$PY" ] || PY=python3
exec "$PY" - <<'PYEOF'
import getpass, pathlib, re, sys, zipfile

INCLUDE = ["app", "config/companies.json", "config/filters.default.json", "run.sh", "run.bat",
           "README.md", "THIRD_PARTY.md", "SECURITY.md", "LICENSE", "requirements.txt", "pytest.ini", "tests"]
SKIP_PARTS = {"__pycache__", ".DS_Store", ".pytest_cache"}
NEVER = re.compile(r"(^|/)(data|\.venv|dist|\.trial|\.testenv|\.testtmp)(/|$)|(^|/)settings\.json$|\.db(-wal|-shm)?$|\.pyc$|(^|/)\.DS_Store$")
EXECUTABLE = {"run.sh"}

version = re.search(r'__version__ = "([^"]+)"', pathlib.Path("app/__init__.py").read_text("utf-8")).group(1)
name = f"f500-jobs-{version}"
out = pathlib.Path("dist") / f"{name}.zip"
out.parent.mkdir(exist_ok=True)

files = []
for item in INCLUDE:
    p = pathlib.Path(item)
    if not p.exists():
        if item == "LICENSE":
            print("Note: there's no LICENSE file, so others have no stated permission to reuse the code.")
            continue
        sys.exit(f"Missing: {item}")
    for f in sorted([p] if p.is_file() else p.rglob("*")):
        if f.is_file() and not SKIP_PARTS & set(f.parts):
            files.append(f)

with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    for f in files:
        info = zipfile.ZipInfo(f"{name}/{f.as_posix()}", date_time=(2026, 1, 1, 0, 0, 0))  # one fixed time: no trace of when or where files were edited
        info.external_attr = (0o755 if f.as_posix() in EXECUTABLE else 0o644) << 16
        z.writestr(info, f.read_bytes(), zipfile.ZIP_DEFLATED)

# check what actually went in
problems = []
with zipfile.ZipFile(out) as z:
    names = [n.split("/", 1)[1] for n in z.namelist()]
    for n in names:
        if NEVER.search(n):
            problems.append(f"should not be shared: {n}")
    for need in ["run.sh", "run.bat", "app/main.py", "app/static/index.html", "config/companies.json", "requirements.txt"]:
        if need not in names:
            problems.append(f"missing: {need}")
    if (z.getinfo(f"{name}/run.sh").external_attr >> 16) & 0o111 == 0:
        problems.append("run.sh isn't marked as runnable")
    home, login = str(pathlib.Path.home()), getpass.getuser()
    for n in z.namelist():
        data = z.read(n).lower()
        if home.lower().encode() in data:
            problems.append(f"contains a path from this computer: {n}")
        if len(login) >= 3 and login.lower().encode() in data:
            problems.append(f"contains this computer's login name: {n}")
if problems:
    out.unlink()
    sys.exit("Not built:\n  " + "\n  ".join(problems))
print(f"Built {out}: {len(names)} files, {out.stat().st_size / 1e6:.1f} MB. Checked: no data, no .venv, no settings.json, no local paths or login name.")
PYEOF
