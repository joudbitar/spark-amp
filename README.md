# spark-amp

Control a Positive Grid Spark 2 amp from a Mac, over Bluetooth, from a web page or the terminal.

The Spark 2 only really wants to be driven from the phone app, and I wanted to change tones and run the looper from my laptop while practicing, or from a script. This talks to the amp directly over Bluetooth LE and exposes it as a small local web app and a `spark` command.

![The page with a saved preset loaded: seven pedals with their knobs, the preset name and tempo, and the looper below](docs/page.png)

## How it works

You start the bridge and open the page. It shows the live rig: the seven slots (gate, comp, drive, amp, mod, delay, reverb), each with its effect and knobs. Turn a knob on the page and the amp changes. The same things work from the terminal:

```
spark                         live rig
spark preset 3                switch to saved preset 3
spark set amp gain 7.5        set a knob, 0 to 10
spark swap amp plexi          load another amp model into the slot
spark tone tones/crunch-plexi.json
spark save 3 "Crunch"         store the live tone in preset 3
spark tuner on
spark loop rec                record, then overdub, with the amp's looper
```

A tone is a small JSON file with only the slots you want to change. `tones/` has a few I use.

## Run it locally

You need a Spark 2, macOS and [uv](https://docs.astral.sh/uv/). Close the phone app first, since the amp takes one Bluetooth connection at a time.

```
git clone https://github.com/joudbitar/spark-amp && cd spark-amp && uv run server.py 4695
```

Then open http://localhost:4695, or link `spark` into your PATH. The first run asks for Bluetooth permission for your terminal.

## How it's built

Python with `bleak` for Bluetooth and `aiohttp` for the local server. The page and the `spark` command both talk HTTP to that one server, so only one process holds the Bluetooth connection.

- The protocol isn't documented. Effect names, parameters and message formats come from [Ignitron](https://github.com/stangreg/Ignitron), [Spark-Parser](https://github.com/paulhamsh/Spark-Parser) and my own dumps of what the amp sends. `catalog-sources.md` lists where each part came from.
- The amp doesn't echo looper commands back, so `looper.py` tracks the looper's phase itself, and it reads the footswitch presses and playhead reports the amp does send.
- Knob changes go to the live preset. A tone survives a preset switch only after `spark save`.

## What it doesn't do

- Loop audio can't be saved, because it doesn't go over Bluetooth.
- Loop playback volume and click volume aren't reachable over Bluetooth either.
- It's only been tested on one Spark 2 and one Mac. Other Spark models probably need changes.
