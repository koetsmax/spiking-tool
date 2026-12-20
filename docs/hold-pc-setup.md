# Setting up a hold PC

A hold PC has to go from powered off to a working client with nobody touching it. Work through
this once per PC. The scripts are in `scripts/`; run them from an administrator PowerShell.

> The PowerShell scripts and the client's hold flow were written without access to a Windows
> PC or the game. Treat the first PC as the test run and expect to adjust details.

## 1. Client configuration

Add to `config.toml` beside the client (existing `name` and `url` stay as they are):

```toml
gamertag = "TheAccountsGamertag"   # exactly as other players invite it; makes this a hold PC
holds = true                        # allow holds from the first connection
client_key = "..."                  # the server's CLIENT_KEY, once the server has one
```

The server gives a hold to the newest PC generation first, and reads the generation from
`name`: `G6-SOT1` goes before `G4-SOT1`, also when the G6 has to be woken while a G4 is already
on. A name without `G<number>` comes last.

`update_prereleases = true` makes this client also install test builds (pre-releases) by
itself. Without it the client only follows the release marked Latest. Either way it updates
only at its start, never during a hold, and only to a higher version than its own. Versions
are the year and week of the build, with a number for every further build of that week:
`2026.51`, `2026.51.1`, `2026.51.2`.

A client without `gamertag` never takes part in holds. After the first connection the
"Holds" tick box in the controller decides whether the PC is used; `holds` in the file only
sets the starting value.

## 2. Windows signs in and starts the client by itself

1. Start `client.exe` once by hand and answer Yes to the one UAC prompt. The client then
   registers the scheduled task `SpikingToolClient` itself. From then on it starts with
   administrator rights without a prompt, both when you double-click it and, on a PC with a
   `gamertag`, 30 seconds after sign-in. The program's folder must contain `config.toml`.
   The template pictures come with `client.exe`: it writes them into `img\` beside itself
   at every start. If the program is moved, the next start asks once more and corrects the task.
   (`scripts\install_startup.ps1` does the same by hand and is only needed when the client
   runs from source through `run_client_admin.bat`.)
2. Automatic sign-in. Without it the PC stops at the sign-in screen after a wake and the
   client only starts once somebody signs in, for example through Remote Desktop. The
   client checks this at every start.

   - A Windows account without a password: nothing to do. The client sees that the account
     has no password and switches automatic sign-in on itself. The log says
     `Automatic sign-in: this account has no password; Windows now signs in as ... by
     itself at every start`.
   - A Windows account with a password: the Holds tab shows "Not ready to run unattended:
     Windows does not sign in by itself". Add one line to `config.toml` and restart the
     client:

     ```toml
     windows_password = "the password of this Windows account"
     ```

     The client checks the password with Windows, stores it the way Sysinternals Autologon
     does (encrypted, as an LSA secret) and removes the line from `config.toml` again; a
     password Windows does not accept is removed too and never stored.

   If the PC still waits at the sign-in screen afterwards (this can happen with a Microsoft
   account instead of a local one), run Sysinternals **Autologon** once instead.
3. `.\scripts\hold_pc_settings.ps1` switches off sleep, hibernate, Fast Startup, the screensaver
   and display power-off, and turns on Wake on Magic Packet on the wired adapter.

Optional `config.toml` keys for this: `start_at_logon = true/false` overrides whether the
client starts at sign-in (default: only with a `gamertag`), `startup_task = false` keeps
the client away from Task Scheduler altogether (every start then asks for permission again),
and `auto_signin = false` stops the client from looking at automatic sign-in.

The client has no window unless `show_console = true` is set. It shows an icon in the
notification area (it may sit behind the `^` arrow): right-click it for **Quit client** and
**Open logs folder**. Quit during a hold closes the game first so the account does not stay
on someone's ship. With the console shown, clicking in it no longer freezes the client (the
client switches the console's QuickEdit mode off).

Remote Desktop can be used to look at a hold PC. Closing a Remote Desktop session normally
leaves the desktop disconnected, where nothing can be captured and the game gets no input.
The client notices that within a few seconds and hands the desktop back to the PC's own
screen (`tscon ... /dest:console`), with the log line `Remote Desktop was closed; the desktop
is back on this PC's own screen`. If Windows refuses the first try, it tries again after a
few seconds. A screen that cannot be captured for those seconds does not end a running hold. The desktop is then unlocked on the PC's own (virtual)
screen, which is what a hold PC needs. `keep_console_session = false` switches this off.
While a Remote Desktop session is open the game runs on the visitor's screen, so do not
connect during a hold unless you have to.

## 3. Wake-on-LAN

1. Wake-on-LAN in the BIOS. On HP business PCs (the ProDesk 400 minis) the client does
   this itself through HP's BIOS interface in Windows: it sets "Wake On LAN" to "Boot to
   Hard Drive" (or "S5 Wake on LAN" to Enable on older models) and switches "S5 Maximum
   Power Savings" off. BIOS changes take effect after the next restart. It cannot do this
   when the BIOS has a setup password. On other makes, switch it on by hand (often "Wake
   on LAN" or "Power on by PCI-E").
2. Use wired Ethernet. The Windows side is set by the client itself every time it starts on
   a PC with a `gamertag`: Wake on Magic Packet on the network adapter that reaches the
   server, "allow this device to wake the computer", and Fast Startup off. What it cannot
   fix (Wi-Fi, an adapter without magic packet support) shows in the controller's Holds tab
   as "Wake-on-LAN problem: ...".
3. Let the client connect to the server once. It reports its MAC address, and from then on
   the PC shows up in the controller's Holds tab even when it is off, with a Wake button.
4. Shut the PC down and press **Wake** in the Holds tab. If it does not start, check the BIOS
   setting and that Fast Startup is off (step 2.3).

The server has to be on the same network as the hold PCs: the wake packet is a broadcast and
does not cross routers or VLANs. In Docker that means host networking (`docker-compose.example.yml`).

### The server in another VLAN

If the hold PCs are in their own VLAN, give the machine that runs the server a second
interface in that VLAN and name it in `WOL_INTERFACE`. The server then also sends every wake
packet out of that interface. It only sends there: clients keep connecting to the server's
normal address.

1. Switch: the port the server is plugged into must carry the hold VLAN tagged, next to its
   normal untagged network.
2. Linux with NetworkManager, where `enp3s0` is the wired interface (`nmcli device status`)
   and `20` the VLAN ID:

   ```
   sudo nmcli connection add type vlan con-name hold-wol ifname hold-wol dev enp3s0 id 20 \
       ipv4.method manual ipv4.addresses 169.254.20.20/32 ipv4.never-default yes ipv6.method disabled
   ```

   The address is only there so the interface can send. With `/32` Linux adds no route for
   the hold network, so normal traffic to and from the hold PCs keeps going through the
   router as before. Do not use DHCP here: an address inside the hold network makes replies
   to the hold PCs skip the router, and a firewall on the router can then drop the connection.
3. `.env` (or the stack's environment in Portainer): `WOL_INTERFACE=hold-wol`, then restart
   the server. Its log says `Wake-on-LAN packets also go out through hold-wol`, or warns
   that the interface does not exist.

## 4. A display without a monitor

The client does this itself at every start on a PC with a `gamertag`, using the open-source
Virtual Display Driver:

- no driver yet: it downloads release 25.7.23 and NefCon from GitHub, checks both against
  fixed checksums, trusts the driver's publisher certificate and installs it,
- the device is switched off (this can happen after a restart): it switches it on,
- `C:\VirtualDisplayDriver\vdd_settings.xml` asks for no monitor or has no 1920x1080 mode:
  it corrects the file and restarts the device,
- the virtual screen has another size: it sets 1920x1080,
- another screen is the main display (a PC without a monitor still shows a 1024x768 screen
  from its graphics card): it makes the virtual screen the main display. The game opens on
  the main display and screen matching captures only that one. This is done while the game
  is closed, at client start and at the start of every hold.

The log lines start with `Virtual display:`. What it cannot fix shows in the Holds tab as
"Not ready to run unattended: ...". The screen itself can only be checked while the desktop
is on the PC, so during a Remote Desktop visit that part waits until the session is closed.
The GPU in `vdd_settings.xml` can stay on `default` on a PC with one graphics card.
`virtual_display = false` in `config.toml` keeps the client away from the driver.

`.\scripts\setup_virtual_display.ps1 -Status` shows what Windows sees; the script's install
and boot task are no longer needed.

Before a GPU driver update: uninstall the virtual driver, update, reinstall. Driver updates
can reorder displays or leave a black screen.

The client checks the display at start and before every hold. On success its log says
`Display check passed`. On failure the PC shows **Display problem** in the Holds tab, with the
reason (locked session, no active display, or capture failed), and is not used.

## 5. Check it end to end

Reboot the PC and leave it alone. Within a couple of minutes it should show as **Ready** in the
controller's Holds tab. If it does not, the client log (`Desktop\logs` for the packaged client)
says how far it got.

## 6. Accepting invites

The client accepts the invite by itself. While a hold waits for its invite, the client looks
in the game window for the words "has invited you to join their crew in High Seas." and
presses Enter when they are there. Nothing is pressed while they are not on screen. The log
then says `The invite is on screen, pressing Enter to accept it`.

The picture it looks for is `img\accept_invite.png`, which comes with `client.exe` like the
other templates. If a game update changes how the invite looks, replace `img/accept_invite.png`
in the repository with a new crop, taken from the game at 800x600 and without the inviting
player's name, and build a new client. A file changed by hand on a PC is put back at the next
client start.

`invite_accept = "manual"` in `config.toml` switches this off: then a person presses Enter on
the hold PC, for example through Remote Desktop (section 2).

Also check the hold accounts' Xbox privacy settings allow invites from people who are not
friends.

## 7. Optional: recognise more join errors

While joining, the client recognises the "connection lost" screen. To recognise other error
screens too, save a crop of the error dialog's Continue button, taken at 800x600, as
`img\error_continue.png` in the repository's `img` folder and build a new client. On one PC
only, the file can also be put into `img\` beside the client by hand: the client leaves
pictures alone that are not part of the build.

## 8. Sound

A hold PC is kept silent: the client mutes every audio output Windows has in use, at its
start, before each hold, and whenever the desktop comes back from Remote Desktop to the PC
itself (that is when the PC's own speaker returns). Inside a Remote Desktop session this mutes
the sound of that session too. `mute_audio = false` in `config.toml` switches it off.
