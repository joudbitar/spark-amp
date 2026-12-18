# Spark 2 control

Joud's Positive Grid Spark 2 amp, driven over Bluetooth LE from the Mac. Built 2026-11-30.

## Use it

- Page: http://spark.localhost (wakeman starts the bridge on first visit, port 4695)
- CLI: `spark` (symlinked into `~/.local/bin`). Works from a Claude session because it only
  talks HTTP to the bridge. Run `spark help` for the full list.

```
spark                         live rig
spark presets | preset 3      list / switch the 8 saved presets
spark set amp gain 7.5        knob, 0-10. slot word or effect name, param name or index
spark set amp gain +1         nudge
spark set reverb type "plate rich"
spark on delay | off drive | toggle mod
spark swap amp plexi          load another model into a slot (fuzzy catalog match)
spark tone tones/x.json       apply a whole tone
spark save 3 "Name"           store the live tone into preset 3 (1-8), name optional
spark release | connect       let go of the amp so the phone app can connect | take it back
spark tuner on|off
spark list [amp]              catalog with param names
```

Slot words: `gate comp drive amp mod delay reverb` (slot 0 to 6, fixed order on the amp).

## Looper (rebuilt 2026-11-30)

Logic lives in `looper.py`; the page section and `spark loop` both call it through `/api/looper*`.

```
spark loop                       phase, layers, tempo, length
spark loop rec                   one button: record > close loop > overdub > end overdub
spark loop play|stop|undo|redo|delete|cancel
spark loop bpm 90 | bars 1|2|4|8|12|16|free | feel straight|shuffle | click on|off
spark loop level 6 | level off   layer level (see below)
spark loop save "slow blues" [--preset] | load "slow blues" | setups | forget "slow blues"
```

- Count-in: the bridge sends `02`, waits one bar, then sends `04`. With fixed bars the amp closes
  the first take by itself (`07` then `08`). Overdubs run until `0c`.
- The amp does not echo commands we send, so `looper.py` tracks the phase itself. It does report
  footswitch presses (`03 75`), the playhead (`03 77`, about every 0.8 s) and layers (`03 78`).
- Each preset carries its own BPM, and switching presets resets the looper tempo. "Keep my tempo"
  (`hold`, on by default) sends the last tempo set here again, but only while no loop exists.
- Tempo and length are locked while a loop exists. The amp stops at 60 s, so long bars at slow
  tempos are refused.
- Layer level sets the amp model's Volume while a layer records and puts it back after. The loop
  records after the amp model, so this should set how loud that layer sits. Not yet confirmed by ear.
- Loop playback volume and click volume are not on Bluetooth. The click follows the Music knob.
- Loop audio can't be saved over Bluetooth. Over USB the Mac could record it (not built).
- Setups (tempo, length, feel, click, level, optional preset) are saved in `looper.json`.
- Timing: count-in and record start are stamped before the BLE send (`SEND_LAG`), not after the
  ack. The ring still trails the sound a little because the amp's position reports arrive late.
  The page's Sync slider moves the ring ahead (default 100 ms, kept per browser).
- Tap fires on press and clicks through Web Audio. Listen plays the tempo on the Mac. Neither uses the amp.
- Click while recording: the amp's click seems to sound only during the count-in. Two answers on the
  page: "On the Mac" (Web Audio ticks on the loop's beat grid during count-in when the amp's is
  off, the take and overdubs; on by default), and "On the amp while recording (test)" = the 6th
  config value, unnamed by Ignitron, exposed as `click_rec`. The amp stores it; what it does is
  not confirmed yet.
- If a SIGTERM leaves `server.py` alive but not listening (it hung once on shutdown), `kill -9` it.
  Wakeman starts a fresh one on the next visit.

## Tone file format

Keys are slot words. Every field is optional. Params take names or indexes. Numbers are
on the 0-10 scale; strings pick a discrete choice.

```json
{"amp":    {"effect": "Plexi", "on": true, "params": {"Gain": 7, "Treble": 6.5}},
 "reverb": {"on": true, "params": {"Level": 3, "Type": "Plate Short"}}}
```

Only `name` and slot words are allowed as top-level keys (anything else errors).

A tone edits the live preset only. Switching presets throws the edits away.
To keep a tone, run `spark save <1-8> "Name"` right after `spark tone`.

## Phone app hand-off

`spark release` (or the "Use phone" button on the page) closes the Bluetooth link and writes
`.released`, so the bridge stays off the amp even after an idle exit and restart.
`spark connect` (or "Reconnect") deletes the flag and the link loop picks the amp up again.

## Saving (works since 2026-11-30)

`spark save` sends the live preset as a full `01 01` with the target byte set to the slot
(0-based), using a fresh UUID. The message is 4 blocks of 0xAD bytes. The amp only takes it
when you send one block at a time and wait for its intermediate ack (`05 01`) before the next
one (`client.send_blocks`, same as Ignitron's sendNextRequest). Sending all blocks at once
gets dropped, which is why the earlier attempts failed. No priming is needed for this path.
A save to a hardware slot answers `05 01` on every block, not a final `04 01`. Confirm by
reading the slot back (the endpoint does this and reports `confirmed`).

## How it works

1. `proto.py` builds and parses messages. Payloads are MessagePack-style, 7-bit encoded,
   framed `01 fe 00 00 53 fe <len> 00x9`, chunks `f0 01 <seq> <xor> <cmd> <sub> ... f7`.
2. `client.py` holds the BLE link: device "Spark 2 BLE", service `ffc0`, write `ffc1`
   (write without response only), notify `ffc2`.
3. `server.py` is the bridge. It caches the 8 presets and the live rig. It listens for amp
   events (knob turns `03 37`, toggles `03 15`, preset buttons `03 38`, tuner `03 64`).
   It serves `/api/*` plus `web/index.html`.
4. `~/Applications/SparkBridge.app` wraps `server.py` so macOS grants Bluetooth. A Claude
   session can't open Bluetooth itself, because Python crashes with no usage string. For ad-hoc
   scripts, use `./term.sh script.py`, which runs through Terminal.app.
5. `catalog.json` holds 76 models with param names, built from Ignitron, paulhamsh/Spark-Parser
   and others (`catalog-sources.md`). Names marked low confidence: ODS50CN, BluesJrTweed,
   6505Plus. All three load fine on this amp.

## The firmware quirk (2.6.2.194)

The amp acks knob changes (`01 04`) and model swaps (`01 06`) but drops them, unless the
message right before is an on/off (`01 15`) whose payload is exactly one byte longer.
`client.primed()` sends a toggle of a made-up name ("XXXX…", length = payload - 3) first.
The amp acks the made-up toggle and changes nothing. Found by testing on 2026-11-30:
- Other message types of the right length don't unlock it.
- A wrong checksum byte doesn't explain it: all 128 values were tried.
- A toggle one byte off in length doesn't unlock it.

## Not working yet

- `01 27` gets no ack (it is the amp's own "stored" notice, `03 27`, not a command).
- Loading a full preset into the live slot (target `0x7f`) is acked, but the amp keeps
  playing the old one. Ignitron follows it with `01 38 00 7f`; not tried yet.
- The reverb on Spark 2 carries an 8th value, and some effects carry one extra (shown as `P7`,
  `P2`, …). Their meaning is unknown.

## Files

| Path | What |
|---|---|
| `dumps/` | read-only snapshots from `dump.py` (`./term.sh dump.py`) |
| `tones/` | tone files |
| `bridge.log` | bridge output |
| `ref` | Spark protocol PDF lives in github.com/paulhamsh/Spark |
