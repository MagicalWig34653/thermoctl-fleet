# Gateway console menu

Board card 14C1F65B. A technician who logs in on the serial console (USB-C
gadget `ttyGS0`, UART `ttyAMA0`/`ttyAMA10`, x86 `ttyS0`) or over SSH with a
certificate lands in a numbered menu, in the spirit of OPNsense's console.
The shell is the emergency exit, not the default. Tests:
`tests/test_image_console.py` (the real script on a real pseudo-terminal;
only the system tools are stubs).

| File | On the device | Purpose |
|---|---|---|
| `thermoctl-console.sh` | `/usr/local/bin/thermoctl-console` | The menu. Plain bash, runs as root. No network, no Python, no thermoctl and no running agent needed: an entry whose tool fails prints "not available" and the menu stays up. |
| `thermoctl-console-profile.sh` | `/etc/profile.d/thermoctl-console.sh` | Hands the interactive login of `techniker` to the menu through `sudo -n`; logging out of the menu ends the session. Fails open: with no menu, sudo or sudoers rule the technician keeps a plain shell. |
| `thermoctl-console.sudoers` | `/etc/sudoers.d/thermoctl-console` | One rule: `techniker` may run `thermoctl-console` with no arguments as root. Mode 0440. |

Installed by `image/common/install.sh` step 4b, so not with
`--no-access-lockdown` (development VMs).

## Entries

1. **Status**: system version, desired/proven agent image digest, fleet
   pairing, agent container, watchdog, time sync, addresses, connections
   (Ethernet, Wi-Fi, LTE), disk, CPU temperature.
2. **Network**: list connections, set Wi-Fi (own profile
   `thermoctl-console-wifi`, passphrase not echoed), LAN static address or back
   to DHCP. Input is validated before NetworkManager sees it.
3. **Reset fleet pairing**: type `RESET`; stops the agent, removes device key,
   token and registration status. The agent must be started again.
4. **Restart services**: agent container, watchdog, NetworkManager, chrony.
5. **View logs**: last 200 lines of agent, watchdog, system; no pager.
6. **Factory reset**: type `FACTORY-RESET`; stops the agent, empties the
   agent's data directory, deletes both Wi-Fi profiles, reboots. The
   watchdog's fallback revision is kept (without it nothing would start).
   Nothing is deleted if the agent cannot be stopped.
7. **Reboot**, 8. **Power off**: ask `yes/no`.
0. **Shell**: warning and `yes/no`, then `bash -l` **as `techniker`, not as
   root** (`runuser`); `exit` returns to the menu.

The menu runs as root and trusts nothing it is given: as uid 0 it resets
`PATH` and ignores `THERMOCTL_CONSOLE_ROOT` (a test-only path prefix), whatever
sudo passes on. Log text is stripped of control characters before it reaches
the terminal. A reset or wipe that leaves files behind says so and does not
reboot. Known limit: a Wi-Fi passphrase is passed to `nmcli` as an argument and
is visible in `ps` for a moment to the local technician account.

Ctrl-C does not end the console; Ctrl-D (end of input, a dropped serial line)
does.

## Not in this stage

- **LTE/APN**: the modem hardware is not decided (card 4366C90C).
- **Update/rollback**: the agent checks digests and the watchdog swaps
  (CLAUDE.md principle 6); a local trigger needs its own decision.
- **Backup**: the agent's backup is encrypted for the cloud; there is no local
  trigger.
- **Lockout after failed logins** (`pam_faillock` in the `login` PAM stack) and a
  **login log sent to fleet** (a new field in `protocol/`, a contract change
  that needs the project owner first).
- **Screen/HDMI**: the owner's decision EA358503 refuses `techniker` on `tty1`.
- **A root shell**: the emergency shell is unprivileged. Whether it should be
  root is the project owner's call.
