# Dashboard administrator

Use **Administrator** in dashboard settings to unlock and lock this browser.
Only actions that require administrator access use this session. Existing
dashboard controls keep their current access rules. Unlocking gives no SSH
or file sharing access. A read-only status token cannot unlock the dashboard.

When you connect over plain HTTP from another device, the dashboard warns you before you sign in.

> This connection is not encrypted. Other devices on this network could see your passphrase when you sign in. On a shared network, use the TeslaUSB hotspot or an SSH tunnel.

You can still sign in. Plain HTTP also exposes the session cookie.
Optional HTTPS is tracked in [#146](https://github.com/unstatusthequo/TeslaUSB/issues/146).

## Enroll or recover access

Choose a unique passphrase. Use one line of 12 to 128 characters in a
plain UTF-8 file. Spaces count. Windows and Unix line endings both work.

1. With the Pi safely shut down and disconnected from power, put the card
   in a computer. Save the line as `teslausb-admin.txt` at the top of the
   boot partition. Eject the card, return it to the Pi and start it.
   If you already have SSH access, leave the card in place and use
   `sudoedit /boot/firmware/teslausb-admin.txt` instead.
2. Open **Administrator**. A pending file message means the file is still
   on the card. Enter the new passphrase and choose **Unlock**.
3. The first unlock attempt saves a salted scrypt digest in
   `/etc/teslausb/admin/admin.key`, removes the boot file, then checks what you
   typed. Even if you mistype it, retry with the passphrase from the file.
   If the file stays pending, check its name, contents and permissions.
   Keep the card private. Deleted text may remain recoverable on the card.

To replace a forgotten passphrase, repeat those steps even during a lockout.
Successful replacement clears the lockout and ends all previous sessions.
If enrollment fails, the lockout stays in effect.

The key belongs to root with mode `0600`. Enrollment
creates the private `/etc/teslausb/admin` directory if missing and leaves
`/etc/teslausb` permissions unchanged. Unlock fails if the private directory
is not owned by root or its mode differs from `0700`.

## Session limits

A reload keeps the session. Each successful administrator request restarts the
30-minute idle timer. The session ends after 12 hours even with activity.
A change of client address requires another unlock. Restarting the web
service clears all sessions. A fifth session replaces the oldest.

Choose **Lock** before leaving the browser. This ends its current session
across tabs. Five wrong attempts pause passphrase checks for everyone for
one minute. Each further failure doubles the delay up to 15 minutes.
