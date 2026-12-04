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

## Limits

- Devices inside racks, automation, clip launching, reordering tracks, and audio clip trims don't sync.
- A plugin only syncs if both people have it. Missing plugins are listed in the app.
- The friend's cursor is placed relative to the Ableton window, and only shows while Ableton is in front.
