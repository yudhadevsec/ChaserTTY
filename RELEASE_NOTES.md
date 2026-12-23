# ChaserTTY v0.1.0 MVP

First public release. ChaserTTY opens the CLI of a simulated Cisco Packet
Tracer device in PuTTY, like a real console cable.

## Features

- PuTTY Raw TCP bridge on 127.0.0.1:2323 to a Packet Tracer device CLI.
- PTMP/IPC client written in plain Python, no extra dependencies.
- Local setup script that generates your own APP_KEY and ExApp definition.
  Keys stay on your machine and are gitignored.
- Device selection by topology index with --device-index.
- Manual socket test tool and unit tests for the protocol codec.

## Tested

Verified end to end on Windows with Cisco Packet Tracer 9.0.1 and Router0:

- PuTTY Raw connection to 127.0.0.1:2323 reaches the Router# prompt.
- show ip interface brief returns the full interface table.
- show version returns the full output, including --More-- paging.
- plink raw show clock returns the router clock and the prompt.
- conf t and no ip domain-lookup typed in PuTTY are accepted by the router.

Unit tests for the PTMP frame codec pass without Packet Tracer.

## Not tested yet

- Switches, PC command prompts, and other Packet Tracer versions.
- Tab completion, arrow-key history, and control keys. Commands are sent
  line by line.
- Multiple simultaneous PuTTY sessions and automatic reconnect.
- The prompt can appear twice after --More-- paging.

## Quick start

1. python tools\setup.py
2. Build extensions\chasertty.pta with Packet Tracer's meta.exe and register
   it under Extensions, IPC, Configure Apps.
3. Open your topology in Packet Tracer.
4. Run start_chasertty.bat.
5. Open PuTTY with connection type Raw, host 127.0.0.1, port 2323.

See README.md for full steps.
