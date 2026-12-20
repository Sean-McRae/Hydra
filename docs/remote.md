# Hydra Remote and Hydra Android

Hydra Remote lets you control a live Hydra session from an Android phone on the
same Wi-Fi network. It works with every agent Hydra can launch, and it attaches
to the terminal itself, so the full CLI works remotely: the conversation
history, prompts, slash commands, menus, and full-screen interfaces.

The APK is available from the
[Hydra Android 0.1.0 release](https://github.com/Sean-McRae/Hydra/releases/tag/android-v0.1.0).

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

3. Open Hydra Android and tap **Local Network**. The app scans your Wi-Fi
   automatically. Tap the session, enter the pairing code, and connect.

4. Use the terminal view to read the session. Type in the message box to send a
   prompt or slash command. Use the key row for Esc, Tab, Ctrl+C, Enter, and the
   arrow keys.

Cloud mode is not available yet. The Cloud card is shown in the app but
disabled.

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
- Discovery packets and status endpoints never contain the pairing code or
  tokens.
- Tokens live in the session host's memory and stop working when the session
  exits or remote access is disabled. The app stores the token for reconnecting.
- `--no-pairing` removes the code step. Use it only on a network you trust.
- Do not expose the remote port to the internet.

## Android app

The app supports Android 8.0+ (API 26). Download the APK from the
[Hydra Android 0.1.0 release](https://github.com/Sean-McRae/Hydra/releases/tag/android-v0.1.0)
or directly from
[hydra-android.apk](https://github.com/Sean-McRae/Hydra/releases/download/android-v0.1.0/hydra-android.apk).

- **Local Network** scans UDP discovery on port `8766` across every Wi-Fi
  broadcast address. No IP address is needed.
- If automatic discovery fails, **Connect by address** accepts the address
  printed by `hydra remote`, for example `192.168.1.20:8765`.
- The terminal view uses xterm.js with a dark theme, scrollback, and live
  resize. A message box and key row make mobile input reliable.

## Troubleshooting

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
- If the session restarted, pair again.

**The phone disconnects**

- The session may have exited. Closing the agent locally closes the remote
  connection too.
- Run `hydra remote --list` to check that the session is still live.
- Use **Reconnect** in the app or scan again.
