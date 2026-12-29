# Change the Raspberry Pi OS password

Choose the OS username when preparing Raspberry Pi OS. Install TeslaUSB under
that account. The dashboard accepts installation accounts with UIDs from
1000 through 60000, excluding `root` and `nobody`. In **Settings → Administrator**, [enroll a separate dashboard
passphrase](ADMIN.md) before using the account controls.

Plain HTTP exposes the dashboard passphrase, session cookie and new OS
password to anyone who can observe the traffic. Use a trusted private
connection, preferably an SSH tunnel if you still have access.

1. Choose **Unlock**, then **Show SSH account**. Check the read-only
   username, UID and home folder. The dashboard counts nonblank, noncomment
   lines in `.ssh/authorized_keys` without displaying the keys.
2. Retype the dashboard administrator passphrase. Enter the new OS password
   twice and choose **Change OS password**. Use 12 to 128 characters with no
   control characters, line breaks or leading or trailing whitespace. The
   dashboard rejects the username and `raspberry` regardless of case.
   System policy may reject other passwords.
3. Choose **Lock**. Keep any existing SSH session open while testing a new
   connection. If the result was uncertain, check access before trying again.

The password change can unlock a locked OS password. It leaves SSH keys,
SSH settings, Samba, sudo rules, Wi-Fi and the dashboard passphrase alone.
The SSH note checks `sshd -T` for localhost. Remote rules may differ.
Changing a password cannot enable disabled SSH password authentication.

## Recover access

Your administrator session and fresh dashboard passphrase prove ownership.
You can reset a forgotten OS password without knowing or displaying it.
If you also forgot the dashboard passphrase or installed before enrollment,
follow the [same boot-file steps](ADMIN.md#enroll-or-recover-access).
After a safe shutdown, put a new dashboard passphrase in
`teslausb-admin.txt` on the boot partition. Start the Pi, unlock with that
passphrase and follow the steps above.

## Use a different username

TeslaUSB ties the home folder, Samba user, sudo rules and service group to
the installation account. An in-place rename could prevent startup.
Keep the original card intact and verify a backup of your recordings.
Prepare a spare card with the new Raspberry Pi OS user and
[install TeslaUSB](../../readme.md) under that user. Verify SSH, dashboard
access and recording on the new installation before retiring the old card.
