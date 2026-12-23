# Hosting UNVEIL in the cloud

This runs UNVEIL on a rented Linux server so it is always on and reachable from a phone or any browser over HTTPS.

## What you need

- A Linux server with Docker installed. 2 CPU cores and 4 GB of memory is a workable minimum.
- A domain or subdomain whose DNS record points at the server's IP address.
- Ports 80 and 443 open to the internet. Nothing else needs to be open.
- An AI model provider account, since a small server cannot run a large model itself.

## Start it

The short way. It asks for your domain, creates the audit key, builds UNVEIL and then asks for the first admin password:

```bash
git clone https://github.com/unveilzero/UNVEIL.git
cd UNVEIL
bash deploy/cloud/setup.sh
```

You type the password twice and it is not shown. UNVEIL stores only a hash of
it, so the password is not in `deploy/cloud/.env`. The script prints the audit
key once. Write it down. The script ends with the address when the app answers.
If the app does not answer, the script shows the end of its log and fails.

Or by hand:

```bash
cp deploy/cloud/.env.example deploy/cloud/.env
# edit deploy/cloud/.env: domain, audit key
. deploy/cloud/lib.sh
compose build
compose run --rm --no-deps odysseus true   # asks for the admin account
compose up -d
```

Open `https://your-domain` and sign in with that account.

The start is refused if the domain or the audit key is missing. Without an
admin account the app stops at start and its log shows the reason.

An older `deploy/cloud/.env` can still have a line that starts with
`ODYSSEUS_ADMIN_PASSWORD=`. It is not used when an admin account exists.
Delete the line. The next `update.sh` removes it from the container too.

## What this setup fixes in place

- Login is required for everything, and there is no loopback bypass.
- Session cookies are only sent over HTTPS.
- The app listens on the server's loopback address. Only the HTTPS front door is public.
- The security layer always enforces, with its audit key supplied from outside the data volume.

## On a phone

Open the address in the phone's browser and choose "Add to Home Screen". UNVEIL then opens full screen from its own icon. The agents and the security layer keep running on the server when the phone is closed.

## Other people's accounts

Create accounts in Settings, Users. Keep them non-admin: an administrator can
run commands on the server. With this cloud setup, model connections added by
an administrator are not shared with other accounts. Each person adds their
own provider key by typing `/setup` in a chat, and that key is used for their
chats only.

## Where agent commands run

Commands an agent runs do not run inside the app. They are handed to a second
container, the command room, which is given the agent workspace and nothing
else: no data directory, no database, no keys and none of the app's settings.
Each command also gets its own private space inside that container, with no
network. The room container itself is on a network with no route to the
internet. If the room is missing or cannot do this, the command is refused.

`update.sh` creates the secret the app and the room share. To see what a
command can reach on your server:

```bash
bash deploy/cloud/check-box.sh
```

## The exit for a network command

A command gets the network only when it asks for it and a person approves
that exact command. An agent asks with a first line that starts with `#!net`
and names 1 to 4 exact host names, for example
`#!net pypi.org files.pythonhosted.org`. The approval card shows the host
names. A request with no valid host name is refused before the card. No
setting and no approval for a full task covers the ask. The approval covers
that one command and no later action.

An approved command still has no network of its own. The room gives it a
gate, a socket file for that one command. Each connection goes through the
gate to the exit proxy, a third container, and starts with the number of the
command and its host names. The command never gets the socket file of the
proxy. The proxy opens a connection only to a host that the command named and
that `deploy/cloud/exit/hosts.txt` holds, on port 443. It writes a record of
each connection that it opens or refuses, with the number of the command.
The output of the command shows the same number. One command can have 32
connections open at one time. The list is empty after install, so no command
gets out until you add a host:

```bash
nano deploy/cloud/exit/hosts.txt
```

Write one exact host name on each line. A change needs no restart. A host
that takes uploads is a way out for data, so keep the list short.
`check-box.sh` shows the list, tests the exit and prints the last records.

The proxy stops a connection that does not start with a TLS hello for the
listed host. In one hour, all commands together can send 8 MB and can make
2,000 connections. After that the proxy refuses or stops each connection
until the hour ends. When a connection ends, a second record gives the bytes
that it sent and received.

A network command runs for at most 10 minutes and never in the background.
A command in the room reads no shell start file from its workspace.

A server with a command room sends no command to a bridge of a client. Each
command runs in the room.

## Public website

The page in `site/` can be served from the same server. Point the website's
DNS record at this server, add `UNVEIL_SITE_DOMAIN` to `deploy/cloud/.env`
(see `.env.example`), and run `bash update.sh`. Leave it unset
and the website stays off the internet.

## Updating

```bash
bash update.sh
```

This does these steps and stops at the first one that fails:

1. It pulls the latest code and builds it. The old version still runs.
2. It copies the database to `backups/` and checks the copy.
3. It starts the new version and waits until the app answers. If the app stops
   or does not answer, the script shows the end of its log and fails.

Each update adds one file to `backups/`. A copy holds the chats and settings
of all accounts, so keep the folder private. The script deletes no copy:
delete old ones yourself.

## Going back to an earlier version

The app changes the database when it starts. A copy from before an update
belongs to the code from before that update. So go back to the old code
first, then put the copy back. An old version does not have the later
security updates: use it only until the problem is solved.

1. Find the old commit.

   ```bash
   cd ~/UNVEIL
   . deploy/cloud/lib.sh
   ls -l backups
   TZ=UTC git reflog --date=iso-local
   ```

   The name of each copy holds its time in UTC. In the second list, find the
   last `pull` before that time. If it is from the same update, the line below
   it starts with the old commit. If that update pulled nothing, the old
   commit is on the `pull` line itself.

2. Get and build the old code. The app still runs. Use the same console as in
   step 1: `compose` comes from `lib.sh`, and an old version can lack that file.

   ```bash
   git switch --detach OLD-COMMIT
   compose build
   ```

   If this asks for `ODYSSEUS_ADMIN_PASSWORD`, add the line
   `ODYSSEUS_ADMIN_PASSWORD=not-used` to `deploy/cloud/.env`. It is not used
   when an admin account exists.

3. Stop the app, put the copy back, and start the old version.

   ```bash
   compose stop odysseus
   mkdir -m 700 data/before-restore
   mv data/app.db* data/before-restore/
   cp backups/app-DATE.db data/app.db
   chown --reference=data/before-restore/app.db data/app.db
   compose up -d
   ```

   Use `sudo` for a file command that is refused. If `APP_DATA_DIR` is set, use
   that folder in place of `data`. When the app works, delete
   `data/before-restore`: it holds a full database.

To return to the newest version, run `git switch -` and then `bash update.sh`.

## Keep in mind

- Chats, files and the audit log live in `./data` on the server. Back it up. `backups/` holds copies of the database only.
- Keep a copy of `UNVEIL_AUDIT_KEY` off the server. Without the original key the audit log cannot be verified.
- Anyone on the internet can reach the login page. Use a long password and keep the server's system updates on.
