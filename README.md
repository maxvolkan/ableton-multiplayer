# Ableton Multiplayer

Two people in one Ableton set over the internet. You see each other's cursors, and knobs, notes, clips, tracks and devices stay in sync.

## Using it

- **Windows:** download `Ableton Multiplayer.exe` from the repo's Releases page ("Latest build").
- **Mac:** install Python from python.org, then in Terminal: `git clone https://github.com/maxvolkan/ableton-multiplayer`.
  Double-click `run_mac.command` in that folder. It updates itself every time you open it.
- One-time step in Ableton: Settings > Link, Tempo & MIDI > Control Surface > **AbletonMultiplayer** (restart Ableton first).
- **Host:** open your set, press **Share my open set**, and send the code. **Friend:** paste the code and press **Join**.

## Testing alone

Ableton can only run once per computer. So: press Share, then in a terminal run `python fake_friend.py <code>`. Run it with no code to go through your own computer only.
A fake cursor glides around Ableton, clicks, and drags real knobs. Everything you change prints in that terminal.

## Files

- `remote_script/AbletonMultiplayer/` runs inside Live.
- `app.py` is the app.
- `relay.py` is the message relay the host runs inside the app.
- `test_sync.py` is an end-to-end check that runs without Ableton.
- `build.bat` builds the Windows .exe locally. GitHub Actions builds both versions on every push.

## What syncs

- Live: knobs (also inside racks), devices and rack chains, notes, clips, samples, Simpler settings, track mute/volume/pan/sends, tempo.
- Private to each computer: solo, record arm, monitoring, view. Play / stop / playhead only when the checkbox is on.
- On save: when one of you saves, the other gets **LOAD THEIR SAVE**. That brings arrangement automation, LFO and macro mappings, warp markers and everything else Live can't sync live. Your previous version goes to the project's Backup folder.
- Plugins only one of you has: the app offers **BOUNCE**. It records those tracks to audio in one real-time pass. The friend hears the audio; you keep the plugin.

## Limits

- Arrangement automation and modulation mappings sync on save, not live (Live doesn't let scripts read or write them).
- Removing a chain from a non-drum rack has to be done on both computers.
- Left/right, the friend's cursor lands at the same fraction of the visible timeline. Press "Optimize Arrangement Width" on both computers to line it up.
