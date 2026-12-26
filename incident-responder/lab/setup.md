# Lab setup

The lab runs in its own WSL system named `incident-lab`. It is for testing on one PC and must never connect to a work or client system.

## 1. Ubuntu (done 25 December 2026)

```powershell
wsl --install Ubuntu-24.04 --name incident-lab --no-launch
```

`/etc/wsl.conf` inside it:

```ini
[boot]
systemd=true
[automount]
enabled=false
mountFsTab=false
[interop]
enabled=false
appendWindowsPath=false
[network]
hostname=incident-lab
[user]
default=root
```

Apply it with `wsl --terminate incident-lab`. Do not use `wsl --shutdown`, which also stops Docker Desktop.

Checked after the restart:

- Ubuntu 24.04.5, systemd `running`, 1.3 GB used.
- The C: drive is not visible and Windows programs do not run.
- There is no `docker` command or Docker socket.
- The one Windows mount left is WSL's own graphics driver folder, which is read-only.
- `docker-desktop` is still the default WSL system.

## Before starting the lab

Quit Docker Desktop first. The two use the same ports, and WSL shares the folder `/mnt/wsl` between all its systems. While Docker Desktop runs, some of its internal service sockets show up there. None of them controls Docker, but the lab must not run beside them.

## 2. Coolify (done 25 December 2026)

Run as root inside `incident-lab`:

```bash
wget -O coolify-install.sh https://cdn.coollabs.io/coolify/install.sh
AUTOUPDATE=false bash coolify-install.sh
```

The installer adds Docker, an SSH server and Coolify, and asks `ifconfig.io` for the public IP address so it can print a link. It took 4 minutes 14 seconds.

Usage reporting was then turned off in the database, before any account existed:

```sql
update instance_settings set do_not_track = true, is_auto_update_enabled = false where id = 0;
```

Checked after the install:

- Coolify 4.7.13 and its Docker engine 29.10.2 run inside `incident-lab`.
- It manages one server, its own `localhost`, and has no apps or accounts.
- Ports 80, 443, 8000, 6001, 6002 and 22 listen on `127.0.0.1` and `::1` only. Port 8000 did not answer through the PC's Wi-Fi address, and Windows has no port forwarding rules.
- The lab uses 4.5 GB of disk and about 1.4 GB of memory.

The first account must be created within 10 minutes of Coolify starting. After that, run `docker restart coolify` inside the lab to get another 10 minutes.

To stop the lab: `wsl --terminate incident-lab`.

## 3. Coolify account and keys (done 25 December 2026)

Sign-up allows 3 tries per 10 minutes, and a rejected password counts as a try. The password must also be absent from known leaks, which the page does not say. To reset, run `docker exec coolify php artisan cache:clear`, then `docker restart coolify`.

`lab/.env` holds two keys. The server key (`read`, `read:sensitive`, `deploy`) can read logs and roll back, and gets a 403 when it tries to edit. The lab key (`read`, `write`, `deploy`) is for the scripts in this folder.

## 4. Deploy and roll back (done 25 December 2026)

The app's code is in `/srv/work/orders-api`. The `lab-git` service shares `/srv/git` at `git://10.0.0.1`, an address that exists only inside the lab.

Coolify 4.7.13 crashes when its API creates an app from a `git://` address, although it accepts the address in its checks. Create the app with `http://10.0.0.1/orders-api.git`, then change `git_repository` to `git://10.0.0.1/orders-api.git` with a PATCH request.

| Action | Result |
|---|---|
| Deploy version 1 (`25c308a`) | live, 19 seconds |
| Deploy version 2 (`f314d8e`) | live, 52 seconds |
| Roll back to `25c308a` with the server key | version 1 live again, 46 seconds |

One request sent just after version 2 was marked `finished` timed out while Coolify swapped containers. A minute later the app answered every time. A workflow that runs during that gap can fail even when the release is good, so the ranking rules must handle it.

## 5. Test apps

`orders-api` and `mailer` passed a local check: health, order list, confirm, wrong token (401), missing address (422), and email count.

## 6. Approval dialog (done 26 December 2026)

Tested with `lab/approval_check.py` in the Claude desktop app (Claude Code 2.1.358), on a PC without the lab.

| Who started the turn | Result |
|---|---|
| Another Claude session | The app could not show the question and cancelled it after 2 seconds. The tool got `not approved: cancel`. |
| A person typing in the session, who approved | The question appeared, and the tool got `approved`. |
| A person typing in the session, who declined | The tool got `not approved: decline`. |

Each case was tried once. A retry or rollback may therefore be refused when nobody typed the request, for example in a scheduled run.
