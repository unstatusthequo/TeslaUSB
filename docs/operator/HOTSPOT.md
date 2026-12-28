# Use a phone hotspot

Use a private, password-protected network. Anyone who can reach the Pi's HTTP administration app can control it. Keep the app off the public internet. A hotspot may isolate clients and prevent access from your phone.

## Set the order

1. Save the home and hotspot connections in NetworkManager on the Pi. Use Raspberry Pi Imager or the local network settings. Keep passwords in NetworkManager. Settings uses the system D-Bus to save WPA credentials. Setup installs python3-dbus. A failed change can restore a secured connection or start the fallback access point. It will not reconnect an open network.
2. From your TeslaUSB checkout, run `sudo python3 scripts/web/services/trusted_wifi.py`. Interactive setup and upgrade also open this guide if the download check fails. Check **connected now on wlan0**. If names repeat, compare the last use time and autoconnect priority. Choose the saved profile by its number.
3. Enter `home` for private unmetered Wi-Fi or `metered` for a hotspot. Leave the upload limit at zero unless you want to approve queued uploads. Put home first. Check the proposed order and type `yes` to save. Rerun the command for each additional change, including removal. Removing trust leaves the saved connection in NetworkManager. Disable autoconnect there for networks you do not trust.

After a password change in Settings, connect to the new secured profile. Keep the old profile saved. Run the guide and select the connected profile. If the Wi-Fi name matches, choose the old entry from the replacement list. Confirm the transfer and the proposed order. This keeps the priority and limit and carries forward spent bytes. If either profile already has usage, the larger spent count applies. A connection change cancels the save. Check the connection before retrying.

**Manual fallback for older checkouts.** Run `nmcli -f NAME,UUID,TYPE,DEVICE connection show` and check which secured profile uses `wlan0`. Run `sudo install -d -m 0755 /etc/teslausb` and `sudoedit /etc/teslausb/networks.json`. Substitute your profile UUIDs below. Keep the file root-owned and writable only by root. Manual UUID changes do not carry over spent bytes.

```json
[
  {"uuid": "11111111-1111-4111-8111-111111111111", "metered": false},
  {"uuid": "22222222-2222-4222-8222-222222222222", "metered": true}
]
```

To forget the active profile, first connect to another secured network. TeslaUSB keeps the saved profile if it cannot confirm a different secured connection. If the replacement disconnects during the switch, TeslaUSB tries to restore the previous secured profile before requesting the fallback access point. If multiple profiles have the same connection name, give them distinct names in NetworkManager before using Connect or Forget. Connect checks and activates the selected UUID. It reports success only when that secured profile is active on `wlan0` with an IPv4 address.

In automatic mode the Wi-Fi monitor tries visible, secured profiles on `wlan0` in file order. It tries the next profile if authentication fails. It can switch back to home when it becomes visible. A switch may disconnect the dashboard. The monitor leaves the forced access point alone. Only visible SSIDs are eligible for explicit retries. NetworkManager handles hidden profiles. After an activation failure, TeslaUSB waits three minutes before retrying that profile. Repeated failures double the delay up to 30 minutes. Reboot clears the delay. While disconnected without a valid list, the monitor can recover a secured saved Wi-Fi profile with autoconnect enabled, in NetworkManager priority order. This recovery grants no bulk access.

The list controls TeslaUSB's automatic selection independently of the saved network order in Settings.

Missing or invalid policies, duplicate UUIDs, open networks, unidentified links and other default interfaces block bulk transfers. A metered indication from NetworkManager also restricts a profile marked unmetered. Use a trusted unmetered connection for setup, updates, manual event uploads and bandwidth tests. Run `sudo python3 scripts/web/services/network_policy.py` from this checkout to test eligibility without changing connections. Exit code zero means eligible.

## Limit metered uploads

By default the phone allows status and no bulk transfers. To allow queued cloud copies, enter `104857600` in the guide and explicitly approve uploads for a cumulative 100 MiB payload allowance. The limit applies to that UUID across reconnects and reboots. Increase the total to grant more. Enter zero to pause. There is no automatic monthly reset.

TeslaUSB reserves the entire selected file group in `/var/lib/teslausb/metered.sqlite` before starting each copy. Failed or interrupted attempts spend their reservation. A group that does not fit stays pending. Keep the database with the installation. Losing or rolling back the database can restore spent allowance.

The allowance counts file payloads. Protocol overhead, metadata checks, status, other applications and local dashboard or file-share traffic are outside the count. Transfers check for link changes about every two seconds plus probe time. Some traffic can cross a new link before the process stops. Use your carrier's controls if you need a billing cap. Keep the Pi on home Wi-Fi throughout installation. Setup checks the official rclone ZIP against the release checksum before installing it. If that fails it tries the distribution package. Check the installed version before using cloud backups. If setup stops during package preparation or an rclone download, it tries to restore the web service and chime timer if they were running and the session service is ready. Interrupted setup or upgrade downloads require a manual retry. Follow the [backup and recovery guidance](../../readme.md#upgrade-or-recover).

## Check progress

On your private network, read `/settings/api/wifi/policy` on the Pi. It returns the link class, whether unrestricted transfers are allowed, remaining upload bytes and cached recording health. A null recording value means there is no fresh sample. This check does not scan footage, disclose network names or include location. It does not add a remote access service.

When home Wi-Fi returns, queued cloud work resumes on the next wake or periodic check. Manual transfers must be restarted. If work stays paused, run the guide to check the connected profile and limit. Check that all default routes use wlan0. The USB gadget, local archive and watchdog operate independently of Wi-Fi.
