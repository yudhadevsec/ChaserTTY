"""One-script local setup for ChaserTTY.

Run this once:

    python tools/setup.py

It generates a local APP_KEY, writes config.local.json and
extensions/chasertty.xml (both gitignored), finds Packet Tracer's meta.exe,
builds extensions/chasertty.pta, and prints the exact registration steps.
The key never leaves this machine. Add --start to launch the bridge after
setup. Use --force to regenerate the key (then re-register the ExApp).
"""
import json
import os
import secrets
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_ID = "net.chasertty.bridge"

XML_TEMPLATE = """<?xml version='1.0' encoding='utf-8'?>
<PT_APP_META>
  <PT_VERSION>8.2</PT_VERSION>
  <IPC_VERSION>1.0</IPC_VERSION>
  <NAME>ChaserTTY</NAME>
  <VERSION>0.1.3</VERSION>
  <ID>{app_id}</ID>
  <DESCRIPTION>PuTTY bridge for Cisco Packet Tracer CLI.</DESCRIPTION>
  <AUTHOR>ChaserTTY Project</AUTHOR>
  <CONTACT>local</CONTACT>
  <EXECUTABLE_PATH>python.exe</EXECUTABLE_PATH>
  <KEY>{app_key}</KEY>
  <SECURITY_SETTINGS>
    <PRIVILEGE>IPC</PRIVILEGE>
    <PRIVILEGE>GET_NETWORK_INFO</PRIVILEGE>
    <PRIVILEGE>MISC_GUI</PRIVILEGE>
    <PRIVILEGE>CHANGE_NETWORK_INFO</PRIVILEGE>
  </SECURITY_SETTINGS>
  <LOADING>ON_DEMAND</LOADING>
  <SAVING>NEVER</SAVING>
  <INSTANCES>1</INSTANCES>
</PT_APP_META>
"""


META_CANDIDATES = [
    r"C:\Program Files\Cisco Packet Tracer 9.0.1\bin\meta.exe",
    r"C:\Program Files\Cisco Packet Tracer 8.2.2\bin\meta.exe",
    r"C:\Program Files (x86)\Cisco Packet Tracer 9.0.1\bin\meta.exe",
]


def find_meta():
    for path in META_CANDIDATES:
        if os.path.isfile(path):
            return path
    return None


def main():
    config_path = os.path.join(ROOT, "config.local.json")
    if os.path.isfile(config_path) and "--force" not in sys.argv:
        print("config.local.json already exists. Use --force to regenerate "
              "(you will need to rebuild and re-register the ExApp).")
        return
    app_key = secrets.token_hex(16)  # 32 hex characters
    with open(config_path, "w", encoding="utf-8") as fh:
        json.dump({"app_id": APP_ID, "app_key": app_key}, fh, indent=2)
        fh.write("\n")
    xml_path = os.path.join(ROOT, "extensions", "chasertty.xml")
    os.makedirs(os.path.dirname(xml_path), exist_ok=True)
    with open(xml_path, "w", encoding="utf-8") as fh:
        fh.write(XML_TEMPLATE.format(app_id=APP_ID, app_key=app_key))
    print("Wrote config.local.json and extensions/chasertty.xml with a fresh local key.")
    pta_path = os.path.join(ROOT, "extensions", "chasertty.pta")
    meta = find_meta()
    if meta:
        result = subprocess.run([meta, pta_path, xml_path],
                                capture_output=True, text=True)
        if result.returncode == 0 and os.path.isfile(pta_path):
            print(f"Built extensions/chasertty.pta with {meta}.")
        else:
            print("meta.exe did not build the ExApp. Output:")
            print((result.stdout + result.stderr).strip()[:500])
            print(f'Build it manually: "{meta}" extensions\\chasertty.pta extensions\\chasertty.xml')
    else:
        print("Packet Tracer meta.exe was not found in the usual locations.")
        print("Build the ExApp manually, adjusting the path:")
        print('  "C:\\Program Files\\Cisco Packet Tracer 9.0.1\\bin\\meta.exe" '
              "extensions\\chasertty.pta extensions\\chasertty.xml")
    print()
    print("Register the ExApp once in Packet Tracer:")
    print("  1. Extensions > IPC > Configure Apps > Add")
    print(f"  2. Choose {pta_path}")
    print("  3. Keep the privileges: IPC, GET_NETWORK_INFO, MISC_GUI,")
    print("     CHANGE_NETWORK_INFO")
    print("  4. Open your topology and leave Packet Tracer open")
    print("  5. Run start_chasertty.bat, then open PuTTY Raw 127.0.0.1:2323")
    print("Never commit config.local.json or extensions/chasertty.xml.")
    if "--start" in sys.argv:
        bridge = os.path.join(ROOT, "src", "chasertty_bridge.py")
        print("Starting the bridge. Ctrl+C to stop.")
        subprocess.run([sys.executable, bridge])


if __name__ == "__main__":
    main()
