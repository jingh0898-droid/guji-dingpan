# -*- coding: utf-8 -*-
"""
把「股基盯盘」打成腾讯云 CloudBase 云函数（HTTP 函数）用的代码包。

用法：
    python build_cloud_package.py

产物：
    cloud/guji-api/index.py        ← 云函数入口（启动器：拉起 server.py，失败时把报错挂到 9000 端口）
    cloud/guji-api/server.py       ← 真正的后端（server.py 的副本）
    cloud/guji-api/web/            ← 前端三件套
    cloud/guji-api/scf_bootstrap   ← HTTP 函数启动脚本（监听 9000 端口）
    cloud/guji-api.zip             ← 上传用的代码包
    cloud/site_pass.txt            ← 访问口令（只生成一次，重复部署不会变）

部署时在云函数里配这些环境变量：
    HOST=0.0.0.0  PORT=9000  CONFIG_FROM_ENV=1  SITE_PASS=<site_pass.txt 里的口令>
"""
import os
import secrets
import shutil
import zipfile

BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "cloud")
FN = "guji-api"
PKG = os.path.join(OUT, FN)

BOOTSTRAP = """#!/bin/bash
# HTTP 云函数启动脚本：必须用运行时对应的绝对路径解释器（Python3.10 -> /var/lang/python310/bin/python3.10）
cd "$(dirname "$0")" || exit 1
PY=""
for p in /var/lang/python310/bin/python3.10 /var/lang/python311/bin/python3.11 \\
         /var/lang/python39/bin/python3.9 /var/lang/python37/bin/python3.7; do
  if [ -x "$p" ]; then PY="$p"; break; fi
done
if [ -z "$PY" ]; then
  echo "scf_bootstrap: no python found under /var/lang" >&2
  ls -1 /var/lang 2>&1 | head -50 >&2
  exit 1
fi
echo "scf_bootstrap: using $PY" >&2
exec "$PY" -u index.py
"""

LAUNCHER = '''# -*- coding: utf-8 -*-
"""云函数入口：拉起 server.py；如果启动失败，把 traceback 挂到 9000 端口，方便排查。"""
import os
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _serve_error(text):
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from socketserver import ThreadingMixIn

    class _Srv(ThreadingMixIn, HTTPServer):
        daemon_threads = True
        allow_reuse_address = True

    class _H(BaseHTTPRequestHandler):
        def do_GET(self):
            body = text.encode("utf-8")
            self.send_response(500)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    port = int(os.environ.get("PORT", "9000"))
    _Srv(("0.0.0.0", port), _H).serve_forever()


try:
    import server
    server.main()
except BaseException:
    err = traceback.format_exc()
    sys.stderr.write(err + "\\n")
    _serve_error("guji-api failed to start\\n\\n" + err)
'''


def main():
    if os.path.isdir(PKG):
        shutil.rmtree(PKG)
    os.makedirs(os.path.join(PKG, "web"), exist_ok=True)
    shutil.copy2(os.path.join(BASE, "server.py"), os.path.join(PKG, "server.py"))
    with open(os.path.join(PKG, "index.py"), "w", encoding="utf-8", newline="\n") as f:
        f.write(LAUNCHER)
    for f in ("index.html", "app.js", "style.css"):
        shutil.copy2(os.path.join(BASE, "web", f), os.path.join(PKG, "web", f))
    with open(os.path.join(PKG, "scf_bootstrap"), "w", encoding="utf-8", newline="\n") as f:
        f.write(BOOTSTRAP)

    zpath = os.path.join(OUT, FN + ".zip")
    if os.path.exists(zpath):
        os.remove(zpath)
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for root, _, files in os.walk(PKG):
            for name in files:
                full = os.path.join(root, name)
                rel = os.path.relpath(full, PKG).replace(os.sep, "/")
                zi = zipfile.ZipInfo(rel, date_time=(2026, 1, 1, 0, 0, 0))
                zi.compress_type = zipfile.ZIP_DEFLATED
                zi.external_attr = (0o755 << 16) if rel == "scf_bootstrap" else (0o644 << 16)
                with open(full, "rb") as fh:
                    z.writestr(zi, fh.read())

    pass_file = os.path.join(OUT, "site_pass.txt")
    if not os.path.exists(pass_file):
        alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
        pw = "guji-" + "".join(secrets.choice(alphabet) for _ in range(10))
        with open(pass_file, "w", encoding="utf-8") as f:
            f.write(pw)
    with open(pass_file, encoding="utf-8") as f:
        pw = f.read().strip()

    print("package : %s (%d bytes)" % (zpath, os.path.getsize(zpath)))
    print("site_pass: %s" % pw)


if __name__ == "__main__":
    main()
