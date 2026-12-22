"""Print the muse.ai cookies of a closed Chrome profile as JSON. Run by muse.py with muse2api's Python.

usage: python muse_cookies.py <chrome> <profile folder>
"""
import json
import subprocess
import sys
import time
from pathlib import Path

import websocket

chrome, profile = sys.argv[1:]


def is_muse(domain):
    domain = domain.lstrip(".")
    return domain == "muse.ai" or domain.endswith(".muse.ai")


port_file = Path(profile) / "DevToolsActivePort"
port_file.unlink(missing_ok=True)
proc = subprocess.Popen([chrome, "--headless=new", "--remote-debugging-port=0", f"--user-data-dir={profile}",
                         "--no-first-run", "--no-default-browser-check", "about:blank"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
try:
    for _ in range(120):
        lines = port_file.read_text().split() if port_file.is_file() else []
        if len(lines) == 2:
            break
        time.sleep(.25)
    else:
        sys.exit("Chrome did not start")
    # Chrome refuses DevTools connections that carry an Origin header.
    ws = websocket.create_connection(f"ws://127.0.0.1:{lines[0]}{lines[1]}", timeout=20, suppress_origin=True)
    ws.send(json.dumps({"id": 1, "method": "Storage.getCookies"}))
    while (reply := json.loads(ws.recv())).get("id") != 1:
        pass
    ws.close()
    cookies = [c for c in reply["result"]["cookies"] if is_muse(c["domain"])]
    json.dump({"cookies": {c["name"]: c["value"] for c in cookies},
               "expires": {c["name"]: int(c["expires"]) for c in cookies if c.get("expires", -1) > 0}}, sys.stdout)
finally:
    proc.terminate()
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        proc.kill()
