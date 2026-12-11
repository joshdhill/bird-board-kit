# Bird Board

![The bird board](docs/screenshot.png)

A live "birds heard today" board for a BirdNET-Go listening station: painted
bird plates that appear as BirdNET-Go hears each species, with counts, the
time, the weather, and a slideshow mode for a TV. It runs as a small web page
on the same computer as BirdNET-Go, and any phone, tablet or TV browser on the
same Wi-Fi can open it.

Works on Windows 10/11 and on Linux, including a Raspberry Pi 4 or 5.


## What You Need
1. BirdNET-Go, installed and listening with a microphone:
   https://github.com/tphakala/birdnet-go
   (Windows: download the Windows zip and run birdnet-go.exe realtime.
    Raspberry Pi: use the install script in BirdNET-Go's README.)
   Set your latitude/longitude in BirdNET-Go's settings so it knows which
   birds live near you.
2. Python 3.9 or newer. Nothing else: the board uses only Python's own
   standard library.
   Windows: https://www.python.org/downloads/ (tick "Add python.exe to PATH").
   Raspberry Pi OS already has it.


## Set Up
1. Put this "bird-board" folder somewhere it can stay
   (Windows: e.g. next to your BirdNET-Go folder; Pi: e.g. /home/pi/bird-board).
2. Open settings.ini in a text editor and fill in:
     place      - the name shown on the board, e.g. Springfield, Ohio
     latitude / longitude - for the weather corner (or leave blank)
     temperature - F or C
     folder     - where BirdNET-Go keeps birdnet.db, if the board can't find it
3. Run the setup:
     Windows:   double-click  "Set up on Windows.bat"
     Linux/Pi:  cd bird-board  then  bash setup-linux.sh
   It starts the board, makes it start by itself after a restart, and prints
   the addresses to open on other screens (also saved in board-address.txt).
4. Open the board:  http://localhost:8099/  on that computer, or
   http://<the computer's address>:8099/  on a phone, tablet or TV.
   Add ?tv to the address for the TV look, e.g. http://192.168.1.20:8099/?tv

If Windows asks whether Python may use the network, choose "Private networks"
and Allow. If phones can't reach it, make sure Windows has your home network
set to Private (Settings > Network & internet > your connection).


## Everyday Use
- Birds appear the first time they're heard each day. "This hour" shows only
  the last hour.
- Tap a bird to see its recordings; mark a wrong one so it drops off the board.
- To keep a species off the board for good, add its name to
  ignore-species.txt.
- The Listening button at the bottom shows whether BirdNET-Go is running.
  On Windows it can switch BirdNET-Go on and off. On Linux, fill in
  start_command / stop_command in settings.ini to make it do the same.
- iPhone: open the board in Safari > Share > Add to Home Screen for an app icon.


## Bird Plates
The board comes with 75 painted plates (cutouts/ and plates.json). A bird
without a plate shows under "Heard but no plate yet". To add your own art,
see the notes at the top of plate-tools/add_plate.py: it cuts a bird off a
cream background and registers it. That tool needs Pillow, numpy and scipy
(pip install pillow numpy scipy). The board itself does not.


## Optional: A Public Copy On Github Pages
To see the board away from home:
1. Make a GitHub repository (e.g. yourname/bird-board) and turn on Pages.
2. Make a fine-grained token for that repository with Contents, Pages and
   Workflows set to Read and write.
3. Create github-publish.txt in this folder with the repository on line 1
   and the token on line 2 (see the top of publish_to_github.py).
4. Run the setup again. It then refreshes the public copy every 15 minutes.
Keep github-publish.txt private: it holds your token.


## Files

```
serve_board.py       the board's web server (the part that runs all the time)
build_live_board.py  builds the board from BirdNET-Go's database
board_settings.py    reads settings.ini
settings.ini         your settings
plates.json, cutouts/  the bird art and its sizes
facts.json           the short facts shown on bird cards
publish_to_github.py optional public copy
setup-windows.ps1, "Set up on Windows.bat", run_server.bat,
  run_server_hidden.vbs, run_board.bat   Windows helpers
setup-linux.sh       Linux / Raspberry Pi setup (systemd service "bird-board")
```

## License

MIT (see LICENSE). Built on [BirdNET-Go](https://github.com/tphakala/birdnet-go), a separate project with its own license.
