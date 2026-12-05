# OhJingJing DMR

**Talk to an LLM over DMR — a self-hosted voice gateway for MMDVM hotspots.**

OhJingJing DMR connects a DMR handheld to a large language model: your voice is decoded on a VPS,
transcribed, answered, synthesized back to speech and transmitted over the air. It ships with a web
admin UI, per-user memory, one-command installation and a protocol-level loopback tester that works
without any radio hardware.

```
Radio ──DMR RF── Hotspot (WPSD / DMRGateway) ──UDP 54000── VPS
                                                            ├─ HBlink3 (private master)
                                                            ├─ DMRBot + md380-emu (vocoder)
                                                            ├─ dmrbot.py (ASR → LLM → TTS)
                                                            └─ dmrweb (Flask admin, :8080)
```

## Features

- **Full voice loop** — AMBE+2 ⇄ PCM, Aliyun ASR, any OpenAI-compatible LLM, FishAudio TTS.
- **Private and group calls** — group calls are answered on the talkgroup; private calls are
  answered privately to the caller's DMR ID.
- **Per-user memory** — a short rolling context plus a long-term profile (nickname, habits,
  dated events) keyed by DMR ID.
- **Web admin** — services, env parameters, prompt, provider health checks, memory browser,
  backups/rollback, logs, and remote hotspot configuration over SSH.
- **Latency tuned** — 3–4.6 s from PTT release to the start of the reply (measured).
- **Reproducible** — `install.sh` builds the vocoder and the bot from source, patches them,
  installs systemd units and locks the firewall down to your tailnet.
- **Testable offline** — `test/dmr_loopback.py` logs in as a fake hotspot and drives the whole
  chain, so you can debug without a radio.

## Requirements

| Item | Notes |
|---|---|
| VPS | Ubuntu 22.04/24.04 or Debian 12+; 1 vCPU / 1 GB; public IPv4 |
| Arch | `arm64` (vocoder runs natively) or `x86_64` (qemu-user wrapper is installed automatically) |
| Hotspot | Raspberry Pi + MMDVM board running WPSD/Pi-Star, SSH access |
| Radio | Any programmable DMR handheld (tested with AnyTone AT-D878UV) |
| Accounts | Aliyun Intelligent Speech, an LLM endpoint, FishAudio |
| Network | [Tailscale](https://tailscale.com/) for the admin UI and hotspot access |

## Quick start (VPS)

```bash
git clone https://github.com/<you>/OhJingJing-DMR.git
cd OhJingJing-DMR

cp install.env.example install.env
$EDITOR install.env          # callsign, two DMR IDs, API keys

sudo ./install.sh
```

The installer prints the web address, the generated admin password and the HBlink passphrase when
it finishes.

Useful flags:

| Flag | Effect |
|---|---|
| `--no-build` | Skip HBlink / DMRBot / md380-emu compilation |
| `--force` | Overwrite an existing `dmrbot.env` and web password |
| `INSTALL_ENV=path` | Read parameters from a specific file |

## Hotspot setup

Run this **on the hotspot** (copy the `hotspot/` directory over first):

```bash
sudo ./hotspot/setup-hotspot.sh \
  --vps-ip 203.0.113.10 --port 54000 \
  --pass '<HBlink passphrase>' \
  --hotspot-id 1234567 --tg 114514 --bot-id 7654321 \
  --pubkey /path/to/vps_id_ed25519.pub
```

It backs up the original configuration, points `DMRGateway` at your VPS, whitelists the bot ID,
installs the SSH key used by the web UI and writes a narrowly scoped sudoers file.

You can also edit `/etc/dmrgateway` later from the **Hotspot** page in the web UI.

## Radio programming

| Setting | Value |
|---|---|
| Frequency | 438.800 MHz |
| Color Code | 1 |
| Timeslot | **TS2** (see limitations) |
| Group call | TX Contact = TG 114514 |
| Private call | Add contact **7654321**, Call Type = Private |

The bot replies on the same timeslot it received, so either slot works in principle.

## Web admin

Bind address `0.0.0.0:8080`, reachable **only from the Tailscale CGNAT range** — the UFW rule
allows `100.64.0.0/10` and the cloud security group keeps 8080 closed.

| Page | What it does |
|---|---|
| Dashboard | Service state, one-click restart, Tailscale peers, quick backup |
| Config | Structured editor for `/etc/dmrbot/dmrbot.env` (secrets masked) |
| Prompt | Edit the persona file online |
| Providers | Connectivity tests for LLM / ASR / TTS |
| Memory | Browse and delete per-ID context and profiles |
| Backups | Create, download, restore, delete |
| Logs | journald tails for each service |
| Hotspot | Read/write `/etc/dmrgateway`, restart gateway services over SSH |

Reset the password:

```bash
sudo -u dmrbot /opt/dmrweb/venv/bin/python /opt/dmrweb/app.py --set-password
```

## How it works

1. The radio transmits AMBE+2 frames; the hotspot forwards them as DMRD packets to HBlink3.
2. DMRBot logs in as a second client, decodes the frames through md380-emu into `rx.wav`.
3. When the stream ends, DMRBot runs `dmrbot.py`: trim → ASR → LLM → TTS → 8 kHz WAV.
4. DMRBot encodes `tx.wav` back to AMBE and transmits it; HBlink3 relays it to the hotspot.
5. The reply is addressed to the talkgroup for group calls, or to the caller for private calls.

A background extractor updates the long-term profile after the audio has been sent, so it never
delays transmission.

## Performance

Measured on an Azure `japaneast` arm64 instance with a Pi Zero 2W hotspot:

| Stage | Time |
|---|---|
| ASR (Aliyun) | 0.8–1.5 s |
| LLM (`deepseek-chat`) | 0.5–0.9 s |
| TTS (FishAudio `s3-pro-free`) | 1.1–2.1 s |
| ffmpeg | 0.07 s |
| **PTT release → transmit start** | **3.0–4.6 s** |

Knobs: `FISH_MODEL=s3-pro` (faster, paid), `MAX_REPLY_LINES`, `MAX_CHARS_PER_LINE`, `LLM_MODEL`,
`TTS_NORMALIZE`.

## Testing without a radio

```bash
# Group call
sudo -u dmrbot /opt/dmrbot/venv/bin/python /opt/dmrbot/test/dmr_loopback.py \
  --id 1234568 --src 1234567 --ts 2 --call group --wav q3.wav --wait 40

# Private call to the bot
sudo -u dmrbot /opt/dmrbot/venv/bin/python /opt/dmrbot/test/dmr_loopback.py \
  --id 1234568 --src 1234567 --ts 2 --call private --dst 7654321 --wav q3.wav --wait 40
```

The test client must be allowed by the HBlink `REG_ACL` / `SUB_ACL` lists.

## Documentation

- [Design](docs/DESIGN.md) — goals, architecture, decision records, detailed design, interfaces,
  security, performance, roadmap.
- [Technical reference](docs/TECHNICAL.md) — installation, configuration reference, operations,
  acceptance tests, troubleshooting, protocol appendix.

## Known limitations

- **TS1 network-to-RF is not forwarded** by DMRGateway on this WPSD build; TS2 works. Use TS2.
- md380-emu is a communication-grade vocoder: short utterances (a single word) transcribe poorly.
- Relative dates ("next Wednesday") are converted by the model; it asks when unsure.
- Voice and text pass through third-party services (ASR, LLM, TTS).

## Security

- The admin UI is reachable only from the tailnet; no public port is opened.
- Secrets live in `/etc/dmrbot/dmrbot.env` (mode 600) and are never rendered back.
- The web process runs as `dmrbot` with sudo limited to three service actions; the hotspot
  sudoers file allows only two service restarts and two config files.
- The private DMR network is protected by a passphrase plus source-ID ACLs.

## Credits

This project stands on the work of others:

- [HBlink3](https://github.com/n0mjs710/hblink3) — private DMR master
- [DMRBot](https://github.com/narspt/DMRBot) — MMDVM voice client
- [md380tools](https://github.com/narspt/md380tools) — MD-380 emulator / AMBEServer
- [WPSD](https://wpsd.radio/), MMDVMHost and DMRGateway by G4KLX
- Aliyun NLS, DeepSeek (or any OpenAI-compatible API), FishAudio

The build scripts fetch and patch upstream sources at install time; their licenses apply to those
components.

## License

GNU General Public License v3.0 — see [LICENSE](LICENSE).

## Disclaimer

Amateur radio regulations differ by country. Automatic transmission, station identification and
third-party traffic may be restricted. Operate only on frequencies you are licensed to use, at low
power, and keep this system private. This is a technical experiment, not legal advice.
