"""A local stand-in for python:3.13-slim-bookworm, because the image registry can't be reached from here."""
import os, shutil, subprocess, sys
from pathlib import Path
R=Path("base"); shutil.rmtree(R,ignore_errors=True)
for d in ("usr/bin","usr/sbin","usr/lib","usr/lib64","usr/local/bin","etc","tmp","root","var/lib/apt/lists","proc","sys","dev","run"): (R/d).mkdir(parents=True)
for l in ("bin","sbin","lib","lib64"): os.symlink("usr/"+l,R/l)
def libs(p):
    for line in subprocess.run(["ldd",p],capture_output=True,text=True).stdout.splitlines():
        f=next((w for w in line.split() if w.startswith("/")),None)
        if f:
            r=Path(os.path.realpath(f)); t=R/("usr"+f if f.startswith("/lib") else f.lstrip("/")); t.parent.mkdir(parents=True,exist_ok=True)
            if not t.exists(): shutil.copy2(r,t)
for b in "sh dash bash cat ls id mkdir chmod chown rm mv cp ln env sleep head grep sed setpriv ps kill tr cut uname install sha256sum".split():
    p=os.path.realpath("/usr/bin/"+b); shutil.copy2(p,R/"usr/bin"/b); libs(p)
for b in ("groupadd","useradd"): shutil.copy2("/usr/sbin/"+b,R/"usr/sbin"/b); libs("/usr/sbin/"+b)
for f in Path("/usr/lib/x86_64-linux-gnu").glob("libnss_*"): 
    t=R/"usr/lib/x86_64-linux-gnu"/f.name; t.parent.mkdir(parents=True,exist_ok=True); shutil.copy2(os.path.realpath(f),t)
shutil.copy2(os.path.realpath("/usr/local/bin/python3.13"),R/"usr/local/bin/python3.13"); os.symlink("python3.13",R/"usr/local/bin/python"); os.symlink("python3.13",R/"usr/local/bin/python3")
libs("/usr/local/bin/python3.13")
for f in Path("/usr/local/lib/homelink-ai").glob("*"):  # libgomp1, libssl3 and libstdc++6, which apt installs in the real build
    os.environ["LD_LIBRARY_PATH"]="/usr/local/lib/homelink-ai"; libs(str(f))
shutil.copytree("/usr/local/lib/python3.13",R/"usr/local/lib/python3.13",ignore=lambda d,n:[x for x in n if x in("test","__pycache__","idlelib") or (os.path.basename(d) in("site-packages","dist-packages") and x!="pip" and not (x.startswith("pip-") and x.endswith("dist-info")))])
for f in (R/"usr/local/lib/python3.13/lib-dynload").glob("*.so"): libs(str(f))
(R/"usr/local/bin/pip").write_text("#!/bin/sh\nexec python -m pip \"$@\"\n"); (R/"usr/local/bin/pip").chmod(0o755)
(R/"usr/bin/apt-get").write_text("#!/bin/sh\necho \"apt-get $* (stand-in, does nothing)\"\n"); (R/"usr/bin/apt-get").chmod(0o755)
(R/"usr/sbin/nologin").write_text("#!/bin/sh\nexit 1\n"); (R/"usr/sbin/nologin").chmod(0o755)
(R/"etc/passwd").write_text("root:x:0:0:root:/root:/bin/sh\n"); (R/"etc/group").write_text("root:x:0:\n"); (R/"etc/shadow").write_text("root:*:1::::::\n"); (R/"etc/gshadow").write_text("root:*::\n"); (R/"etc/nsswitch.conf").write_text("hosts: files dns\n"); (R/"etc/login.defs").write_text("SYS_UID_MIN 100\nSYS_GID_MIN 100\n")
(R/"etc/ssl/certs").mkdir(parents=True); shutil.copy2("/root/.ccr/ca-bundle.crt",R/"etc/ssl/certs/ca-certificates.crt")
shutil.copytree("/usr/share/zoneinfo",R/"usr/share/zoneinfo",symlinks=True)
os.chmod(R/"tmp",0o1777)
shutil.rmtree(R/"usr/local/lib/homelink-ai",ignore_errors=True)
