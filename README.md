# 4Runner maintenance dashboard

A web dashboard (hosted free on GitHub Pages) and a Raspberry Pi notifier for a 2004 4Runner 4.0L V6 4WD.

```
4runner-dashboard  (PUBLIC repo, GitHub Pages)    4runner-data  (PRIVATE repo)
  index.html   ── reads/writes via GitHub API ──▶   data/schedule.json      service list + intervals
  pi/          ── Pi pulls schedule, pushes miles ─▶ data/service_log.json   every service record
                                                      data/odometer.json      current miles
                                                      data/vehicle.json       truck details
```

**Why two repos:** GitHub Pages publishes everything in the repo it serves, even if that repo is private. So the app code lives in a public repo with no data in it, and your records stay in a private repo that only your token can read.

## Setup (≈15 min, from your laptop)

1. **Create the data repo:** on GitHub, make a new **private** repo called `4runner-data`. Upload the four files from the `4runner-data/data/` folder into a `data/` folder.
2. **Create the dashboard repo:** make a new **public** repo called `4runner-dashboard` and upload everything in this folder.
3. **Turn on Pages:** in `4runner-dashboard`, go to Settings → Pages → Source: *Deploy from a branch* → `main` / root → Save. Your dashboard will be at `https://<username>.github.io/4runner-dashboard/`.
4. **Make a token:** go to GitHub → Settings → Developer settings → Fine-grained tokens → Generate. Under Repository access, choose *Only select repositories* → `4runner-data`. Under Permissions, set **Contents: Read and write**. Set the expiration to a year.
5. **Connect each device:** open the dashboard on your laptop and phone, go to Settings, and enter your username, `4runner-data`, `main`, and the token. On the phone, use Share → *Add to Home Screen* so it opens like an app.

The token is stored only in that browser. If you lose a device, revoke the token on GitHub and make a new one.

## Claude features (receipt reading + Ask your truck)

- **Receipt tab:** take a photo or pick a PDF and Claude fills in a log entry. You check and fix every field before anything saves. The receipt image is stored in the data repo's `receipts/` folder and linked from the History entry.
- **Ask bar (Due tab):** typing shows matching records instantly, with no AI involved. Tap **Ask** and Claude answers from your own log, schedule and due list, and says so when the records don't have the answer.
- **Setup:** create an API key at platform.claude.com, set a monthly spend limit there, then paste the key into Settings → Claude. A receipt or question costs a few cents or less.
- **How it works:** this is a personal, bring-your-own-key design. The browser calls the Claude API directly (with the `anthropic-dangerous-direct-browser-access` header), and the key lives only in that browser's storage. That's fine for one person on their own devices. A multi-user version would put the key behind a small server (e.g. a Cloudflare Worker) instead.

## Pi notifier

```bash
git clone https://github.com/<username>/4runner-dashboard.git
cd 4runner-dashboard/pi && ./install.sh
nano ~/.config/4runner-maint/config.json        # token + state_dir
python3 maintenance_notifier.py --status        # check sync + what's due
python3 maintenance_notifier.py --simulate 40   # bench test popups and ding
```

- **Mileage:** reads OBD speed (python-OBD over the OBDLink SX), multiplies by `tire_factor` (1.034 for 265/70R17 vs stock 265/65R17), and adds it up. When you enter an odometer reading on the dashboard, the Pi recalibrates to it on its next sync and adds any miles driven since you entered it.
- **Startup:** for 15 s it lists everything that is overdue or due within 1,000 mi or 30 days. Tap to dismiss.
- **Driving:** when a service crosses 1000 / 500 / 100 / 20 miles left, it shows an 8 s banner and plays a ding. Each warning fires once.
- **Offline:** everything works from the local cache. It syncs every 10 min when there's internet (home Wi-Fi or phone hotspot).
- **Read-only SD card:** if you set up the overlay filesystem, point `state_dir` at a writable spot (a small separate partition or a USB stick). Otherwise the mileage count resets every boot.
- **Speaker:** the Pi 5 has no headphone jack. Use a USB speaker, or an I2S amp (MAX98357A) with a small speaker. Test with `aplay ~/.local/share/4runner-maint/ding.wav`, and change `sound_command` if your device needs `-D`.

## Editing the schedule

`data/schedule.json` is the single source of truth for intervals, parts, fluids, torque specs and notes. Edit it on GitHub, and both the dashboard and the Pi pick up the change. Anything marked `"verify": true` should be confirmed against your owner's manual, factory service manual, or a VIN parts lookup.
