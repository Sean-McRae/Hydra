# Hydra Remote and Hydra Android

Hydra Remote lets you control a live Hydra session from an Android phone on the
same Wi-Fi network. It works with every agent Hydra can launch, and it attaches
to the terminal itself, so the full CLI works remotely: the conversation
history, prompts, slash commands, menus, and full-screen interfaces.

The APK is available from the
[Hydra Android 0.3.2 release](https://github.com/Sean-McRae/Hydra/releases/tag/android-v0.3.2).

## Quick start

1. Start a session in a terminal, as usual:

   ```bash
   hydra claude --bypass
   ```

2. In a second terminal, make that session remote:

   ```bash
   hydra remote
   ```

   Hydra lists active sessions. Select one and press Enter. Hydra prints the
   address and a 6-digit pairing code.

3. Open Hydra Android. Chat finds your model server on Wi-Fi by itself. For a
   live session, tap **Remote**: the app scans your Wi-Fi automatically. Tap
   the session, enter the pairing code once, and connect. The app remembers
   this device for later sessions on the same computer.

4. Use the terminal view to read the session. Type in the message box to send a
   prompt or slash command. Use the key row for Esc, Tab, Ctrl+C, Enter, and the
   arrow keys.

### Chat and Remote (Hydra Android 0.3.2)

The app opens straight into **Chat**. On Wi-Fi it scans the phone's subnet for
a model server (Hydra gateway `8731`, Hydra proxy `8002`, llama.cpp `8003`,
Ollama `11434`, Crucible `8745`, LM Studio `1234`, local OpenAI servers
`8080`), picks the first one that answers `/v1/models`, selects a model, and
saves it. No IP address is typed. Chats, memory, and any API key stay on the
phone. Manual address and API key are under **Model & settings → Connection
details**.

Long chats keep their context. The app counts tokens against a budget sized to
the model, summarizes older turns automatically when a chat grows too long,
and shows the summary in an expandable **Earlier context compacted** card. A
**Compact chat** action and context meter are in the composer menu. The active
chat reopens on launch, and an interrupted reply keeps its partial text with a
retry action.

A live remote session opens in a **Chat** tab by default when the host provides
a transcript (the transcript feature is included in Hydra main). The Chat tab
shows user messages, agent replies, thinking, tool calls with input and output,
file changes, and streaming live updates. Switch to **Terminal** at any time for
the real terminal stream. Older Hydra hosts show an "update Hydra" notice in
the Chat tab and the terminal keeps working.

## How it works

- Every interactive `hydra <agent>` launch runs the agent under a local PTY
  hosted by the `hydra` process. Local terminal input, output, colors, resize,
  and Ctrl+C behave normally.
- The session host keeps a scrollback buffer (the last 8 MB of terminal output).
  A phone that connects later receives that snapshot, then live output.
- `hydra remote` talks to the session host over a private Unix socket in
  `~/.config/hydra/run`. That starts a local HTTP/WebSocket server and a UDP
  discovery responder. The remote server lives inside the session host, so it
  stops when the session exits.
- Hydra Android speaks WebSocket to the session. Input and output are the raw
  terminal byte stream, so anything that works locally works remotely.
- Remote resizing uses the phone's terminal size. When the last remote client
  disconnects, the session returns to the local terminal size.

## Commands

```bash
hydra remote                 # pick a session from a menu and enable remote access
hydra remote --list          # list active sessions and their remote state
hydra remote <session-id>    # enable a specific session directly
hydra remote --off           # pick a session and disable remote access
hydra remote --off <id>      # disable a specific session directly
```

Options:

| Option | Effect |
|---|---|
| `--list` | List active Hydra sessions |
| `--off` | Disable remote access for the chosen session |
| `--port PORT` | HTTP/WebSocket port (default `8765`; tries the next 9 ports if busy) |
| `--discovery-port PORT` | UDP discovery port (default `8766`) |
| `--bind ADDR` | Bind address (default `0.0.0.0`) |
| `--no-pairing` | Do not require a 6-digit pairing code |
| `--wsl-mirrored` | Inside WSL: set `networkingMode=mirrored`, open the Windows and Hyper-V firewall ports, and exit |

Only one session per computer can be remote at a time. Disable the current one
before enabling another.

Sessions must be started from an interactive terminal through Hydra. Sessions
started before this feature existed, or non-interactive runs such as
`hydra claude -- --version`, do not register a session host.

## Security

- Hydra Remote is for trusted local networks. Traffic is plain HTTP/WebSocket,
  not TLS.
- By default, a device must enter the 6-digit pairing code shown in the
  terminal before it receives a token. Failed attempts are rate-limited.
- After one successful pairing, the computer keeps a SHA-256 hash of that
  device token in `~/.config/hydra/remote-devices.json` (mode `0600`). The same
  device can then connect to later sessions on that computer without a new
  code. New devices still need the current code.
- Delete `~/.config/hydra/remote-devices.json` to revoke paired devices, or use
  **Pair again** in the app to clear the phone's saved token and pair it anew.
- Discovery packets and status endpoints never contain the pairing code or
  tokens.
- The app stores its device token for its computer address. A rejected token
  asks for pairing; a temporary network error keeps the token and shows a retry
  message.
- `--no-pairing` removes the code step. Use it only on a network you trust.
- Do not expose the remote port to the internet.

## Android app

The app supports Android 8.0+ (API 26). Download the APK from the
[Hydra Android 0.3.2 release](https://github.com/Sean-McRae/Hydra/releases/tag/android-v0.3.2)
or directly from
[hydra-android.apk](https://github.com/Sean-McRae/Hydra/releases/download/android-v0.3.2/hydra-android.apk).

- **Chat** opens straight into a chat. On Wi-Fi it scans the phone's subnet for
  the Hydra gateway (`8731`), Hydra proxy (`8002`), llama.cpp (`8003`), Ollama
  (`11434`), Crucible (`8745`), LM Studio (`1234`), and local OpenAI servers
  (`8080`), picks the first one that answers `/v1/models`, selects a model, and
  saves it. No IP address is typed. Manual address and API key stay under
  **Model & settings → Connection details** as a fallback.
- **Remote** scans UDP discovery on port `8766` across every Wi-Fi broadcast
  address. No IP address is needed.
- If automatic discovery fails, **Connect by address** accepts the address
  printed by `hydra remote`, for example `192.168.1.20:8765`.
- The terminal view uses xterm.js with a dark theme, scrollback, and live
  resize. A message box and key row make mobile input reliable.

## WSL (Windows Subsystem for Linux)

WSL2 uses a private NAT network by default. Its Linux address (usually
`172.x.x.x`) is not on your Wi-Fi or Ethernet network. A phone on the LAN
cannot reach it, and UDP discovery sent from WSL never reaches the LAN. This is
the usual reason the **Remote** tab finds nothing when Hydra runs in WSL.

### Recommended: mirrored networking

Mirrored networking makes WSL share the Windows LAN interfaces and IP address.
It requires Windows 11 22H2 or newer.

1. In WSL run:

   ```bash
   hydra remote --wsl-mirrored
   ```

   This adds `networkingMode=mirrored` under `[wsl2]` in
   `C:\Users\<you>\.wslconfig` (backup: `.wslconfig.hydra-backup`). It also
   opens Windows Firewall and the WSL Hyper-V firewall for TCP `8765` and UDP
   `8766`. Approve the Windows permission prompt once.

   You can also edit `.wslconfig` by hand and run the firewall commands in an
   Admin PowerShell:

   ```ini
   [wsl2]
   networkingMode=mirrored
   ```

   ```powershell
   New-NetFirewallRule -DisplayName "Hydra Remote" -Direction Inbound -Action Allow -Protocol TCP -LocalPort 8765 -Profile Private
   New-NetFirewallRule -DisplayName "Hydra Remote Discovery" -Direction Inbound -Action Allow -Protocol UDP -LocalPort 8766 -Profile Private
   New-NetFirewallHyperVRule -Name "Hydra Remote WSL TCP" -DisplayName "Hydra Remote" -Direction Inbound -Action Allow -VMCreatorId "{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}" -Protocol TCP -LocalPorts 8765
   New-NetFirewallHyperVRule -Name "Hydra Remote WSL UDP" -DisplayName "Hydra Remote Discovery" -Direction Inbound -Action Allow -VMCreatorId "{40E0AC32-46A5-438A-A0B2-2B479E8F2E90}" -Protocol UDP -LocalPorts 8766
   ```

   The Hyper-V firewall rules are required in mirrored mode. Windows Firewall
   alone does not let LAN traffic reach the WSL network.

2. If Hydra changed `.wslconfig`, restart WSL from Windows PowerShell:

   ```powershell
   wsl --shutdown
   ```

3. Reopen WSL, start your Hydra session, and run `hydra remote`. Hydra opens
   the Windows firewall automatically if it is missing. The printed address is
   the Windows LAN address, and the **Remote** tab discovers the session like any
   other Linux host.

If Windows is on a Public network profile, the rules Hydra adds work on every
profile.

### Fallback without mirrored networking

TCP forwarding lets the phone connect by address, but UDP discovery still needs
mirrored networking. In Admin PowerShell on Windows:

```powershell
netsh interface portproxy add v4tov4 listenaddress=0.0.0.0 listenport=8765 connectaddress=<WSL-IP> connectport=8765
New-NetFirewallRule -DisplayName "Hydra Remote" -Direction Inbound -Action Allow -Protocol TCP -LocalPort 8765 -Profile Private
```

Use the WSL address from `hydra remote` (for example `172.25.16.223`) as
`<WSL-IP>`. Then, in the app, tap **Connect by address** and enter the Windows
LAN address with port `8765` (for example `192.168.1.20:8765`). The app's scan
will not find WSL in NAT mode. WSL1 shares the Windows network directly and
needs no setup.

## Troubleshooting

**The Remote tab finds nothing when Hydra runs in WSL**

- WSL2 NAT hides the session from the LAN. See [WSL networking](#wsl-windows-subsystem-for-linux).
- Run `hydra remote --wsl-mirrored`, approve the Windows firewall prompt, run
  `wsl --shutdown` if WSL was switched, then start the session and run
  `hydra remote` again. In mirrored mode, the WSL Hyper-V firewall blocks the
  ports until this rule exists.

**`hydra remote --list` shows no sessions**

- Start the agent from an interactive terminal with `hydra <agent>`.
- Keep the session running. Remote access belongs to the live session.
- Update Hydra with `hydra update`; older versions do not host PTY sessions.

**The app cannot find the session**

- Put the phone and computer on the same Wi-Fi network.
- Allow UDP port `8766` and TCP port `8765` through any firewall.
- Some guest or public Wi-Fi networks block device-to-device traffic. Use a
  private hotspot or disable AP isolation.
- Tap **Scan again**. If it still fails, tap **Connect by address** and enter
  the address shown by `hydra remote`.

**Pairing code is rejected**

- Check the code in the terminal where you ran `hydra remote`. Run
  `hydra remote <id>` again to print it.
- After several wrong attempts, wait a minute and try again.
- A paired device normally skips the code in later sessions. If the app asks
  again, the computer's `remote-devices.json` may have been cleared or the
  computer address may have changed. Enter the code shown by `hydra remote`
  once.

**The phone disconnects**

- The session may have exited. Closing the agent locally closes the remote
  connection too.
- Run `hydra remote --list` to check that the session is still live.
- Use **Reconnect** in the app or scan again. After a new session starts and
  `hydra remote` is enabled again, the same device reconnects without a new
  pairing code.
