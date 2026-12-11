# Bird Board

A live "birds heard today" board for a [BirdNET-Go](https://github.com/tphakala/birdnet-go) listening station. Each species BirdNET-Go hears shows up as a painted plate with how many times it was heard. The board also has the weather, a TV slideshow mode, and a way to fix wrong IDs.

![The bird board](docs/screenshot.png)

It runs on the same computer as BirdNET-Go (Windows 10/11 or Linux, including a Raspberry Pi 4 or 5). Any phone, tablet or TV browser on your Wi-Fi can open it. It needs no accounts or keys, and nothing to install beyond Python.

---

## Quick start

**You need:** BirdNET-Go already running with a microphone, and Python 3.9 or newer.

### Windows

1. **Install Python** from [python.org/downloads](https://www.python.org/downloads/). On the first screen, tick **"Add python.exe to PATH"**.
2. **Download this project:** the green **Code** button → **Download ZIP**. Right-click the zip → **Extract All**. Move the folder somewhere it can stay, such as your Documents.
3. **Open `settings.ini`** in Notepad and fill in your place name (and latitude/longitude if you want the weather). Save it.
4. **Double-click `Set up on Windows.bat`.**
   - If Windows says *"Windows protected your PC"*, click **More info → Run anyway**. This happens with any downloaded script.
   - If Windows asks whether Python may use the network, choose **Private networks → Allow**.
5. The board opens in your browser. It also starts by itself whenever you log in.

### Raspberry Pi / Linux

```bash
git clone https://github.com/joshdhill/bird-board-kit
cd bird-board-kit
nano settings.ini          # your place name, and latitude/longitude for the weather
bash setup-linux.sh        # asks for your password once, to start the board at boot
```

The setup prints the board's address when it's done.

### Open it on other screens

The setup prints addresses like `http://192.168.1.20:8099/` (they're also saved in `board-address.txt`). Type one into any browser on the same Wi-Fi.

- **TV look:** add `?tv` to the end, e.g. `http://192.168.1.20:8099/?tv`, then cast that tab or open it on a smart-TV browser.
- **iPhone:** open it in Safari → Share → **Add to Home Screen** for an app icon.

---

## Settings (`settings.ini`)

| Setting | What it does |
|---|---|
| `place` | The name under "Heard today", e.g. *Springfield, Ohio* |
| `latitude`, `longitude` | Turns on the weather corner. Blank hides it. Copy them from BirdNET-Go's settings. |
| `temperature` | `F` or `C` |
| `timezone` | Blank uses the computer's own time zone |
| `port` | The board's address port (default 8099) |
| `[birdnet] folder` | Where BirdNET-Go keeps `birdnet.db`, if the board can't find it by itself |
| `[birdnet] port` | BirdNET-Go's web port (default 8080) |
| `start_command`, `stop_command` | Linux only: lets the board's Listening button switch BirdNET-Go on and off (see below) |

The board picks up changes within a few seconds.

---

## Everyday use

- Birds appear the first time they're heard each day. **This hour** shows only the last hour.
- **Tap a bird** to see its recordings, and mark a wrong one so it drops off. This marks the detection as a false positive in BirdNET-Go too.
- **Hide a species for good** (a car alarm that sounds like a bird, say): add its name to `ignore-species.txt`.
- **Listening** (bottom right) shows whether BirdNET-Go is running. On Windows it can switch BirdNET-Go on and off.
- **Music** (♪) opens Spotify's own player for background music. Sign in inside it for full songs.

### Linux: letting the Listening button switch BirdNET-Go

BirdNET-Go's install script usually sets it up as a service called `birdnet-go` (check with `systemctl status birdnet-go`). To let the board start and stop it without a password, run `sudo visudo -f /etc/sudoers.d/bird-board` and add one line (use your own user name):

```
pi ALL=(root) NOPASSWD: /usr/bin/systemctl start birdnet-go, /usr/bin/systemctl stop birdnet-go
```

Then in `settings.ini`:

```ini
start_command = sudo systemctl start birdnet-go
stop_command  = sudo systemctl stop birdnet-go
```

---

## Troubleshooting

| Problem | Fix |
|---|---|
| **The board says it can't find BirdNET-Go's database** | Put the folder that holds `birdnet.db` in `settings.ini` under `[birdnet] folder`. |
| **No birds, but BirdNET-Go is hearing them** | Check BirdNET-Go's own page (http://localhost:8080). If it lists detections today, check the `folder` setting above. |
| **A phone or TV can't open the address** | Both must be on the same Wi-Fi. On Windows, set your network to **Private** (Settings → Network & internet → your connection). Allow Python through the firewall if asked. |
| **The address with numbers stopped working** | Your router gave the computer a new number. Open `board-address.txt` for the new one, or use the `.local` address listed there. |
| **No weather corner** | Fill in `latitude` and `longitude` in `settings.ini`. |
| **Windows: nothing happens after setup** | Open `setup-result.txt` and `server-log.txt` in the folder: they say what went wrong. |
| **Pi: is it running?** | `systemctl status bird-board`, and `journalctl -u bird-board -f` for its log. |

To remove it: on Windows, delete the **Bird Board** shortcut from your Startup folder (Win+R → `shell:startup`). On Linux, run `sudo systemctl disable --now bird-board`.

---

## Safety and privacy

- **Keep it on your home network.** The board is meant for your own Wi-Fi. Don't forward its port on your router or expose it to the internet. Anyone who can open it can mark birds wrong and (on Windows) turn listening on or off.
- **Nothing leaves your home** except the weather lookup: your latitude/longitude go to Open-Meteo.
- **The optional public copy** (below) leaves out your place name and sunrise/sunset times. It does show which birds were heard and when.
- `github-publish.txt` holds a GitHub token. It's listed in `.gitignore`, so it can't be committed by accident. Never share it.

---

## Optional: a public copy on GitHub Pages

To check your board away from home:

1. Create a GitHub repository (e.g. `yourname/bird-board`) and turn on **Pages** in its settings.
2. Create a [fine-grained token](https://github.com/settings/personal-access-tokens) for just that repository with **Contents**, **Pages** and **Workflows** set to *Read and write*.
3. Create `github-publish.txt` in this folder: the repository on line 1, the token on line 2.
4. Run the setup again. It then refreshes the public copy every 15 minutes.

## Adding your own bird art

A bird without a plate shows under "Heard but no plate yet". To add one, see the notes at the top of `plate-tools/add_plate.py`. It cuts a bird off a plain cream background and registers it. That tool needs `pip install pillow numpy scipy`; the board itself doesn't.

---

## Files

| File | What it is |
|---|---|
| `serve_board.py` | The board's small web server (the part that keeps running) |
| `build_live_board.py` | Builds the board from BirdNET-Go's database |
| `settings.ini`, `board_settings.py` | Your settings, and the code that reads them |
| `plates.json`, `cutouts/` | The bird art and sizes |
| `facts.json` | The short facts on bird cards |
| `ignore-species.txt` | Species to keep off the board |
| `Set up on Windows.bat`, `setup-windows.ps1`, `run_server.bat`, `run_server_hidden.vbs`, `run_board.bat` | Windows setup and helpers |
| `setup-linux.sh` | Linux / Raspberry Pi setup (a systemd service called `bird-board`) |
| `publish_to_github.py`, `pages-workflow.yml` | The optional public copy |

---

## Credits and licenses

- **This project's code** is MIT licensed (see `LICENSE`). It comes with no warranty.
- **Bird plates** (`cutouts/`) are the project author's own work, shared under the same MIT license as the code.
- **Weather data** by [Open-Meteo.com](https://open-meteo.com/), under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). Its free API is for non-commercial use. The board credits it, with BirdNET-Go, behind the small ⓘ at the bottom right.
- **[BirdNET-Go](https://github.com/tphakala/birdnet-go)** is a separate project with its own license (CC BY-NC-SA 4.0, non-commercial). This board doesn't include any of its code; it only reads BirdNET-Go's results on your own computer.
- **Music** plays through Spotify's own embedded player.

This is a hobby project, not affiliated with BirdNET, the Cornell Lab of Ornithology, Open-Meteo or Spotify.
