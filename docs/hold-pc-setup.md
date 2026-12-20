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
invite_accept = "manual"            # see step 6
```

A client without `gamertag` never takes part in holds. After the first connection the
"Holds" tick box in the controller decides whether the PC is used; `holds` in the file only
sets the starting value.

## 2. Windows signs in and starts the client by itself

1. Automatic sign-in: run Sysinternals **Autologon**, enter the account's password once. It is
   stored encrypted. Without this the PC stops at the sign-in screen and nothing can run.
2. Start `client.exe` once by hand and answer Yes to the one UAC prompt. The client then
   registers the scheduled task `SpikingToolClient` itself. From then on it starts with
   administrator rights without a prompt, both when you double-click it and, on a PC with a
   `gamertag`, 30 seconds after sign-in. The program's folder must contain `config.toml` and
   `img\`. If the program is moved, the next start asks once more and corrects the task.
   (`scripts\install_startup.ps1` does the same by hand and is only needed when the client
   runs from source through `run_client_admin.bat`.)
3. `.\scripts\hold_pc_settings.ps1` switches off sleep, hibernate, Fast Startup, the screensaver
   and display power-off, and turns on Wake on Magic Packet on the wired adapter.

Optional `config.toml` keys for this: `start_at_logon = true/false` overrides whether the
client starts at sign-in (default: only with a `gamertag`), and `startup_task = false` keeps
the client away from Task Scheduler altogether (every start then asks for permission again).

The client has no window. It shows an icon in the notification area (it may sit behind the
`^` arrow): right-click it for **Quit client** and **Open logs folder**. Quit during a hold
closes the game first so the account does not stay on someone's ship.

Do not use Remote Desktop on a hold PC. Disconnecting an RDP session locks the console, and a
locked session can neither be captured nor take key presses.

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
does not cross routers. In Docker that means host networking (`docker-compose.example.yml`).

## 4. A display without a monitor

1. `.\scripts\setup_virtual_display.ps1` installs the Virtual Display Driver and a boot task
   that re-enables it at every start.
2. In `C:\VirtualDisplayDriver\vdd_settings.xml` keep one monitor at 1920x1080, 60 Hz, and name
   the PC's real GPU so the game renders on it.
3. Windows Settings > System > Display: make the virtual monitor the main display.
4. Reboot and run `.\scripts\setup_virtual_display.ps1 -Status`.

Before a GPU driver update: uninstall the virtual driver, update, reinstall. Driver updates
can reorder displays or leave a black screen.

The client checks the display at start and before every hold. On success its log says
`Display check passed`. On failure the PC shows **Display problem** in the Holds tab and is not
used, with the reason in the client log (locked session, no active display, or capture failed).

## 5. Check it end to end

Reboot the PC and leave it alone. Within a couple of minutes it should show as **Ready** in the
controller's Holds tab. If it does not, the client log (`Desktop\logs` for the packaged client)
says how far it got.

## 6. Accepting invites (needs testing first)

The one step that could not be worked out away from a real PC is how the client accepts an
incoming invite. Until a route is confirmed, `invite_accept = "manual"` means a person accepts
the invite on the PC; everything else in a hold is automatic, so a whole hold can already be
tested that way.

To find an automatic route, on a hold PC with the game on the main menu:

```
python tools/manual/test_accept_invite.py guide
python tools/manual/test_accept_invite.py "keys: win+g, wait 2, enter"
```

- `guide` holds the Xbox button of a virtual controller, which is how a controller accepts the
  Windows invite pop-up. It needs the ViGEmBus driver.
- `keys: ...` replays any sequence of keys, waits and clicks you find that works.

Put the working value in `config.toml` as `invite_accept`. Also check the hold accounts'
Xbox privacy settings allow invites from people who are not friends.

## 7. Optional: recognise more join errors

While joining, the client recognises the "connection lost" screen. To recognise other error
screens too, save a crop of the error dialog's Continue button, taken at 800x600, as
`img\error_continue.png`.
