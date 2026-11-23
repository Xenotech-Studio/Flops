#!/usr/bin/env python3
"""Hidden Electron + isolated relay/Core + real Vite acceptance for Desktop port UI."""
from __future__ import annotations
import os, socket, subprocess, sys, tempfile, time
from pathlib import Path
import redis
from portfwd_e2e_harness import Accounts, Core, Limits, RedisPairingAuthority, Relay, TestSandbox

ROOT = Path(__file__).resolve().parents[2]
DESKTOP = ROOT / "FlopsDesktop"

def main() -> int:
    with TestSandbox() as sandbox, redis.Redis(unix_socket_path=sandbox.socket, db=7) as r:
        base = Path(tempfile.mkdtemp(prefix="flops-portfwd-ui-", dir=sandbox.root.parent))
        relay = Relay(RedisPairingAuthority(r), Limits(grant_ttl_s=20.0, revalidate_interval_s=1.0))
        accounts = Accounts(r); user="pf_ui_alice"; dev_a="dev_ui_A"; dev_b="dev_ui_B"
        a=Core(base,"exporter",user,dev_a,accounts.login(user,dev_a),relay.url)
        b=Core(base,"importer",user,dev_b,accounts.login(user,dev_b),relay.url)
        vite_dir=base/"vite"; vite_dir.mkdir(); source=vite_dir/"main.js"
        (vite_dir/"index.html").write_text('<!doctype html><div id="version">boot</div><script type="module" src="/main.js"></script>',encoding="utf-8")
        source.write_text("document.querySelector('#version').textContent='v1';\nif(import.meta.hot) import.meta.hot.accept();\n",encoding="utf-8")
        vite=subprocess.Popen([str(ROOT/"FlopsWeb/node_modules/.bin/vite"),"--host","127.0.0.1","--port","0"],cwd=vite_dir,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
        try:
            port=None; deadline=time.time()+15
            while time.time()<deadline:
                line=vite.stdout.readline() if vite.stdout else ""
                print("[vite]",line.rstrip())
                if "Local:" in line:
                    port=int(line.rsplit(":",1)[1].split("/",1)[0]);break
            if not port: raise RuntimeError("Vite did not start")
            a.start();b.start()
            for core in (a,b):
                rc,out,err=core.cli("pair");assert rc==0,(out,err)
            rc,out,err=a.cli("export",str(port),"--name","real-vite");assert rc==0,(out,err)
            profile=f"/tmp/flops-probe-port-ui-{os.getpid()}"
            env=os.environ.copy();env["HOME"]=str(b.home);env["FLOPS_VITE_SOURCE"]=str(source)
            with socket.socket() as probe:
                probe.bind(("127.0.0.1",0)); env["FLOPS_UI_IMPORT_PORT"]=str(probe.getsockname()[1])
            cmd=[str(DESKTOP/"node_modules/.bin/electron"),str(DESKTOP/"scripts/test-port-forward-ui-electron.cjs"),f"--user-data-dir={profile}","--disable-gpu"]
            result=subprocess.run(cmd,cwd=DESKTOP,env=env,text=True,timeout=150)
            print(f"UI_E2E_EXIT={result.returncode}")
            return result.returncode
        finally:
            for core in (b,a):
                try: core.stop()
                except Exception: pass
            relay.stop()
            vite.terminate()
            try:vite.wait(5)
            except subprocess.TimeoutExpired:vite.kill();vite.wait()

if __name__ == "__main__": raise SystemExit(main())
