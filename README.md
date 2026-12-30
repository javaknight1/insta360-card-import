# insta360-card-import

Put your Insta360 SD card in a Raspberry Pi. It copies everything to your drive, checks every file, and shows the progress on the
Pironman 5 case's screen until it says **SAFE TO REMOVE**.

> **Early version.** Built and used on one setup: Raspberry Pi 5, Pironman 5 case, Debian 13, an Insta360 X5 card. Check your copies
> before you wipe a card. Not affiliated with Insta360 or SunFounder.

## What it does

1. **Detects** a card in the Pi's SD slot. Cards that aren't from an Insta360 are left alone.
2. **Mounts it read-only.** Nothing on the card is ever changed or deleted; you format it in the camera.
3. **Copies every file**, including previews and file types it doesn't know, in the same folders as on the card.
4. **Verifies** by reading the card a second time and comparing SHA-256 checksums with the copy on the drive.
5. **Lists the card again** and only then says it's safe to remove.

Pull the card halfway and it continues next time. A file on the drive is never overwritten: same name but different content means
both are kept. A card you didn't wipe only has its new files copied.

**Duplicates are skipped.** A video that is already on the drive under another name, in another folder or from another card isn't
kept twice: its checksum must match, and the existing copy is read again first. Files under 10 MB are always kept, because cameras
write many tiny ones that look the same but belong to different recordings.

| Screen | Meaning |
|---|---|
| `Copying 43%`, `Verifying 80%` | Working |
| `SAFE TO REMOVE` | Every file has a verified copy |
| `Not Insta360` | Nothing copied |
| `DON'T WIPE CARD` | Not finished; the reason is shown. Put the card back in to continue |

## Requirements

- Linux on arm64 or amd64, with Docker (or with systemd and Python 3.9 or newer)
- A built-in SD slot (`/dev/mmcblk*`) and a system that runs from another disk. USB card readers aren't supported yet.
- Optional: a Pironman 5 case with SunFounder's `pironman5` software, for the screen. Without it, progress goes to the log.

## Install with Docker

1. Create the folder on your drive. The hidden `.card-import` folder tells the service that the right drive is mounted:

   ```bash
   mkdir -p /mnt/media/insta360/.card-import
   ```

2. Get [docker-compose.yml](docker-compose.yml) and change `/mnt/media/insta360` to your folder:

   ```bash
   curl -O https://raw.githubusercontent.com/javaknight1/insta360-card-import/main/docker-compose.yml
   ```

3. Start it. **If a card is already in the slot, the import starts right away.**

   ```bash
   docker compose up -d
   ```

Docker keeps it running and starts it at boot. Watch it with `docker logs -f card-import`; update with
`docker compose pull && docker compose up -d`.

It isn't a `privileged` container, but mounting cards needs the powerful `SYS_ADMIN` permission and your `/dev` folder. The compose
file explains each permission.

## Install without Docker

```bash
git clone https://github.com/javaknight1/insta360-card-import.git
cd insta360-card-import
sudo bash install.sh /mnt/media/insta360
```

This sets up a systemd service. To update, `git pull` and run the same command again. Watch it with
`sudo journalctl -u card-import -f`. The screen uses the Python libraries that come with the Pironman software.

Run one or the other, not both.

## Settings

All optional. In `docker-compose.yml`, or in `/etc/card-import.env` without Docker (then `sudo systemctl restart card-import`):

| Setting | Default | |
|---|---|---|
| `NTFY_URL`, `NTFY_TOKEN` | none | phone alerts through an [ntfy](https://ntfy.sh) topic, e.g. `https://ntfy.example.com/my-topic` |
| `CARD_IMPORT_UID`, `CARD_IMPORT_GID` | 1000 | who owns the copies |
| `CARD_IMPORT_RESERVE_GB` | 50 | space to always keep free on the drive |
| `CARD_IMPORT_I2C_BUS` | 1 | the screen's I2C bus |

## Good to know

- Verifying reads the whole card again, so an import takes about twice as long as the copy alone.
- Don't delete the `.card-import` folder in the destination. It holds the index of verified files, and if it's missing the service
  refuses to copy, in case the drive isn't mounted.
- If the Pironman stats page doesn't come back, restart the service, or turn the OLED on in the Pironman dashboard.

**Uninstall** (your footage stays): `docker compose down`, or without Docker `sudo systemctl disable --now card-import`, then delete
`/etc/systemd/system/card-import.service` and `/usr/local/lib/card-import`.

## Development

`python3 -m unittest test_card_import` on Linux; it only uses temporary folders.

Releases: push a tag like `v0.2.0`. GitHub then runs the tests, publishes the image for arm64 and amd64 to
`ghcr.io/javaknight1/insta360-card-import` and writes the release notes.

## License

MIT
