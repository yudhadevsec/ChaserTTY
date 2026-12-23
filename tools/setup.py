"""One-time local setup for ChaserTTY.

Generates a local APP_KEY, writes config.local.json (gitignored), and writes
extensions/chasertty.xml with the same key so you can build and register the
ExApp in Packet Tracer. The key never leaves this machine.
"""
import json
import os
import secrets
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_ID = "net.chasertty.bridge"

XML_TEMPLATE = """<?xml version='1.0' encoding='utf-8'?>
<PT_APP_META>
  <PT_VERSION>8.2</PT_VERSION>
  <IPC_VERSION>1.0</IPC_VERSION>
  <NAME>ChaserTTY</NAME>
  <VERSION>0.1</VERSION>
  <ID>{app_id}</ID>
  <DESCRIPTION>PuTTY bridge for Cisco Packet Tracer CLI.</DESCRIPTION>
  <AUTHOR>ChaserTTY Project</AUTHOR>
  <CONTACT>local</CONTACT>
  <EXECUTABLE_PATH>python.exe</EXECUTABLE_PATH>
  <key>{app_key}</key>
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
    print("Next: build the ExApp with Packet Tracer's meta.exe, register it under")
    print("Extensions > IPC > Configure Apps, then run start_chasertty.bat.")
    print("See README.md for the full steps. Never commit config.local.json.")


if __name__ == "__main__":
    main()
