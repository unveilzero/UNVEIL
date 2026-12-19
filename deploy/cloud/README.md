# Hosting UNVEIL in the cloud

This runs UNVEIL on a rented Linux server so it is always on and reachable from a phone or any browser over HTTPS.

## What you need

- A Linux server with Docker installed. 2 CPU cores and 4 GB of memory is a workable minimum.
- A domain or subdomain whose DNS record points at the server's IP address.
- Ports 80 and 443 open to the internet. Nothing else needs to be open.
- An AI model provider account, since a small server cannot run a large model itself.

## Start it

The short way, which asks for your domain and creates the password and audit key for you:

```bash
git clone https://github.com/unveilzero/UNVEIL.git
cd UNVEIL
bash deploy/cloud/setup.sh
```

It prints the address, the first admin password and the audit key once. Write them down.

Or by hand:

```bash
cp deploy/cloud/.env.example deploy/cloud/.env
# edit deploy/cloud/.env: domain, admin password, audit key
docker compose --env-file deploy/cloud/.env \
  -f docker-compose.yml -f deploy/cloud/docker-compose.cloud.yml up -d --build
```

Open `https://your-domain`. Sign in as `admin`, then change the password.

The start is refused if the domain, the admin password or the audit key is missing.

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

## The containment check

Run it on a machine with Docker, not on the server. The results folder must
exist and must be outside the repository.

```bash
mkdir -p ~/unveil-check-results
bash deploy/check/run.sh ~/unveil-check-results
```

## Public website

The page in `site/` can be served from the same server. Point the website's
DNS record at this server, add `UNVEIL_SITE_DOMAIN` to `deploy/cloud/.env`
(see `.env.example`), and start again with the command above. Leave it unset
and the website stays off the internet.

## Updating

```bash
bash update.sh
```

This pulls the latest code and restarts the app, the same as running:

```bash
git pull
docker compose --env-file deploy/cloud/.env \
  -f docker-compose.yml -f deploy/cloud/docker-compose.cloud.yml up -d --build
```

## Keep in mind

- Chats, files and the audit log live in `./data` on the server. Back it up.
- Keep a copy of `UNVEIL_AUDIT_KEY` off the server. Without the original key the audit log cannot be verified.
- Anyone on the internet can reach the login page. Use a long password and keep the server's system updates on.
