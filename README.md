# mcsync: take turns hosting one Minecraft server

One of you hosts at a time. Everyone always connects Minecraft to **`flexbois`** (a name for your own PC, the same as `localhost`), and mcsync forwards the connection to whoever is hosting. When the host stops, the next player in priority order takes over with the latest world. Players get kicked once and rejoin with the same server entry.

The server folder is stored in two places:

| Part | What's in it | Where it lives | Why there |
|---|---|---|---|
| **Pack** | mods, config, libraries, `run.bat`, server jar | private **GitHub** repo | Rarely changes; git downloads only what changed, and there's no daily cap |
| **World** | `world/`, `server.properties`, ops, whitelist, bans, usercache | **Backblaze B2** | Changes every session; only changed region files are sent |

Everything is free and needs no credit card:

| Piece | Service | Free limit |
|---|---|---|
| Private network between your PCs | Tailscale | 6 users |
| Pack | GitHub private repo | Keep it under about 1 GB; no single file over 100 MB |
| World | Backblaze B2 | 10 GB stored, about 1 GB downloaded per day |
| "Who is hosting" lock | Cloudflare Workers + Durable Object | far more than you'll use |

## How it works

- `python mcsync.py` first updates your pack from GitHub. Only the changes are downloaded; the first run downloads the whole pack. Then it checks the lock.
  - **Someone is hosting:** you're a player. The forwarder on `localhost:25565` passes your connection to their server over Tailscale.
  - **Nobody is hosting:** you take the lock, download only the world files that changed since you last had the world, and start the server.
- While hosting, mcsync renews the lock every 20 s and uploads the world every 10 minutes (`backup_minutes`).
- Type `stop` and mcsync stops the server, uploads the world, and releases the lock. The next waiting player takes over within about 15 s, plus 10 s for each priority step below the top.
- **If the host's PC crashes,** the lock expires after 90 s and someone else takes over from the last auto-save. When the crashed player comes back, mcsync notices their unsent changes:
  - If nobody hosted in between, it uploads those changes first.
  - If someone did, it moves the old files aside to `server-backup-<date>` instead of deleting them.

## Joining a group (friends start here)
You need a Windows PC and an **invite code** from the group owner.

1. Ask the owner which Tailscale account to sign in with (your group's shared one, or your own after accepting their invite). If the group has no shared GitHub token, also accept the GitHub invite for the modpack repo.
2. Get this folder:
   ```powershell
   git clone https://github.com/RockerBot/MCSync.git
   ```
   (No Git yet? On the GitHub page click *Code → Download ZIP* and unzip it. Setup installs Git for you.)
3. Double-click **`setup.bat`** and paste your invite code when asked.

Setup installs and checks everything you need: Python, Tailscale, and, if your PC will host, Java 21, rclone, Git, the modpack (about 600 MB) and a firewall rule. Windows may ask for permission a few times; click **Yes**. If something still needs fixing, it tells you what; fix it and run `setup.bat` again.

Then double-click **MCSync** on your desktop (or `play.bat`) and join the server **`flexbois`** in Minecraft. Keep the MCSync window open while you play, even when someone else hosts. Your Minecraft needs the same mods as the server.

## Inviting a friend (the owner)
1. Give them access:
   - **Tailscale:** tell them the group's shared Tailscale login, or invite their own account (admin console → *Users → Invite users*).
   - **GitHub:** nothing to do if you've set a `pack_token` (see below). Otherwise add their GitHub account as a collaborator on the modpack repo.
2. Make their invite code:
   ```powershell
   python mcsync.py invite B
   ```
   This saves `invite-B.txt` and copies the code to your clipboard, and adds B to the end of the hosting order. The name must be unique in the group.

### Hosting order
When the host stops, the player who is first in the order takes over first. Everyone shares one order, kept by the lock service, so you change it from any PC without touching anyone's files:
```powershell
python mcsync.py order A C B
```
```powershell
python mcsync.py order
```
- The first command sets the order; running mcsync windows pick it up within 15 s. The second shows it.
- Players not on the list come after everyone on it.
- A new PC keeps its place as long as it uses the same name: make the invite with that name.
- The order only matters when a host leaves. Whoever starts mcsync while nobody is hosting becomes the host.
3. Send the code **privately**. It holds the lock secret, the B2 key and the GitHub token. Anyone who has it can change your world and your modpack.

### A shared GitHub token (so friends need no GitHub account)
Log in to GitHub as the account that owns the modpack repo, then go to *Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token*:
- **Repository access:** *Only select repositories*, and pick the modpack repo only.
- **Permissions:** *Contents: Read and write*. Leave everything else at *No access*.
- **Expiration:** choose the longest it allows. When it expires, generate a new one and send everyone a fresh invite.

Put it in your `mcsync.json` as `"pack_token": "github_pat_..."`. Every invite you make after that includes it. mcsync then uses it for all pack downloads and `publish-pack` pushes, and never stores it in git's own settings.

## Setting up a new group (the owner, once)
You only do this once. Friends who join use the invite code instead.


### 1. Tailscale
1. One person creates a tailnet at tailscale.com and invites the others (up to 6 users free).
2. Everyone installs Tailscale and signs in.
3. On every PC that may host, allow the server port through the Windows firewall. Run this in an **admin** PowerShell:

```powershell
New-NetFirewallRule -DisplayName "mcsync server" -Direction Inbound -Protocol TCP -LocalPort 25566 -Action Allow
```

### 2. Git and the pack repo
1. Install Git:
```powershell
winget install Git.Git
```
2. One person creates an **empty private** GitHub repo, for example `our-modpack`, and adds the others as collaborators (*Settings → Collaborators*).
3. The first time git talks to GitHub, a sign-in window appears. Sign in with your own GitHub account.

### 3. Backblaze B2
1. Sign up at backblaze.com (no card needed) and create a **private** bucket, for example `ourmc-world`.
2. In the bucket's *Lifecycle Settings*, choose **"Keep prior versions for this number of days: 7"**. This gives you a free 7-day undo for the world.
3. Under *Application Keys*, create a key for that bucket. Share the keyID and applicationKey with the group privately.

### 4. rclone
```powershell
winget install Rclone.Rclone
```
```powershell
rclone config
```
In `rclone config`, make a new remote named `b2`, of type `b2`, using the keyID as *account* and the applicationKey as *key*. Accept the defaults for everything else.

### 5. Lock service
You need a free Cloudflare account (no card) and Node.js.
```powershell
cd worker
```
```powershell
npx wrangler login
```
```powershell
npx wrangler deploy
```
```powershell
npx wrangler secret put SHARED_SECRET
```
For the secret, make up a long random string, for example the output of `[guid]::NewGuid()`. `deploy` prints the URL, like `https://mcsync-lock.<you>.workers.dev`. Share the URL and the secret with the group.

### 6. Config
1. Copy `mcsync.example.json` to `mcsync.json` and fill it in. `mcsync.json` is git-ignored because it holds the secret.

| Key | Meaning |
|---|---|
| `name` | Your name. **Must be different for each player.** |
| `priority` | Only used if no shared order is set with `python mcsync.py order`. 0 takes over first, then 1, 2… |
| `can_host` | `false` on a PC too weak to host. That player needs no git, rclone or Java. |
| `server_dir` | The server folder. mcsync **owns** this folder: git and rclone keep it matching the shared copy. |
| `server_command` | How the server starts, run inside `server_dir`. For Forge or NeoForge use `"run.bat"`; otherwise something like `"java -Xmx6G -jar server.jar nogui"`. |
| `server_port` | The port the real server listens on (default 25566). mcsync writes it into `server.properties`. |
| `server_name` | The name to type in Minecraft (default `flexbois`). Setup adds it to the PC's hosts file, pointing at the forwarder. `localhost` always works too. `""` turns it off. |
| `listen_port` | The forwarder port on your own PC (default 25565, so Minecraft only needs `localhost`). |
| `pack_repo`, `pack_branch` | The GitHub repo URL and branch for the pack. |
| `pack_token` | Optional. A fine-grained GitHub token for the pack repo that everyone shares, so nobody needs their own GitHub access. See *A shared GitHub token*. |
| `pack_object_format` | `"sha1"` (normal) or `"sha256"`. Must match how the GitHub repo was created, or the first push fails with a "hash algorithm" error. Clones pick it up automatically. |
| `rclone_remote` | For example `b2:ourmc-world/world`. |
| `world_paths` | What goes to B2 instead of git. Add any mod data that lives outside `world/` and changes while playing, for example `"journeymap"` or `"dynmap"`. |
| `exclude` | rclone patterns inside `world_paths` to skip, for example `["world/dynmap/**"]`. |

2. Everyone who can host needs the right **Java** version installed.

### 7. Upload the pack and the world
Put the complete server folder (server jar or `run.bat`, `libraries`, `mods`, `config`, `world`, …) in `server_dir`, then run:
```powershell
python mcsync.py seed
```
This:
1. Turns `server_dir` into a git repo, writes a `.gitignore` that keeps `world_paths` and logs out of it, and pushes the pack to GitHub.
2. Uploads the world files to B2.

If any pack file is over 100 MB, it stops and lists them before pushing.

### 8. Invite everyone else
See *Inviting a friend* above. Each friend gets the world from B2 the first time they host. Worlds are usually a few hundred MB, so they fit inside B2's 1 GB/day free download.

## Every day
Double-click **MCSync** on your desktop (or `play.bat`). It updates mcsync itself and the modpack, then joins whoever is hosting or hosts for you.
1. In Minecraft, add one server with address **`flexbois`** and leave it there. Never use a Tailscale IP: it stops working when the host changes.
2. When you're done hosting, type **`stop`** in the mcsync window and wait for "Released the host lock". **Don't just close the window:** Windows kills it before the upload can finish. If that does happen, the next time you start mcsync it uploads your changes first.
3. While hosting, anything else you type goes to the server console (`say hi`, `op Steve`, …).
4. When the host changes, you'll be disconnected. Wait for the new host to start (download plus modded startup, usually 1–2 minutes), then click the same server again. A client-side auto-reconnect mod can do that click for you.

## Changing mods or configs
Make the change in your `server_dir` (add or remove jars in `mods/`, edit `config/`), then run:
```powershell
python mcsync.py publish-pack -m "added Create 6.0"
```
Everyone else gets it the next time they start mcsync. The next host runs the new pack; a running server keeps its pack until it stops. Remember that players also need matching **client** mods. mcsync shows a note when the host's pack version differs from yours.

When mcsync updates your pack, any unpublished edits you made to pack files are reset to the published version and saved to `pack-local-changes-<date>.patch` next to `mcsync.py`. Many mods rewrite their config files on startup, so these patches are often harmless noise and can be deleted.

## Other commands
```powershell
python mcsync.py status
```
```powershell
python mcsync.py force-release
```
```powershell
.\setup.bat
```
- `status` shows who is hosting, the world revision, and your pack version against the latest on GitHub.
- `setup.bat` re-checks everything (Tailscale, lock, Java, rclone, modpack, firewall) and fixes what it can.
- `force-release` clears a stuck lock. Only use it if nobody is really hosting. A stale lock also clears itself after 90 s.

## What can go wrong
- **The host's PC crashes:** you lose at most `backup_minutes` of play.
- **The host loses internet for more than about 75 s:** someone else may take over. The old host then shuts down its server and does **not** overwrite the shared world. Its copy is saved to `<rclone_remote>-orphans/<name>-<date>` so nothing is lost.
- **Two people with the same `name`:** don't do this. Same-named players count as the same host.
- **A mod keeps data outside `world/`** (some map and claim mods do): add that folder to `world_paths`, otherwise each host would have their own copy.
