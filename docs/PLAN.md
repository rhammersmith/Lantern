# Lantern shared plan

This is a sanitized snapshot of the on-box plan file the admin bot reads
(first 6,000 characters). Operational diary, account status, and local
inventory notes were removed for publication.

## How the box is put together

The Raspberry Pi 5 (8 GB) serves an offline library (Kiwix), a web front
end, Ask (retrieval plus local Gemma through llama-server), a priority
LLM queue (`prepper-llmgate`, admin requests first), maps and routing,
a supplies directory, and a Grok-powered admin bot with a Gemma fallback.
ZIMs and models live on an SSD at `/srv/prepper-data`, with
`/srv/prepper/zim` and `/srv/prepper/models` as symlinks. The admin bot
is reachable on Tailscale and at `/admin` on the hotspot and LAN after
password login (PAM), with lockout and Confirm cards for risky tools.
File edits are backed up under `/srv/prepper/agent/backups`. Ask also
goes through llmgate on port 8081.

## Open ideas

1. Meshtastic LoRa node (Heltec V3 or LilyGO T-Beam, US 915 MHz) on Pi USB, with an off-grid text page on the hotspot.
2. RTL-SDR dongle for NOAA weather radio (162.400–162.550 MHz) and a capture page on the hotspot.
3. LoRa Ask bot: a second node paired to a phone; the Pi sends the question to Ask and replies in short pieces.
4. Optional model retune (only if requested): smaller vision projector, measure the draft model, stop using the big model to rewrite search queries, unload when idle. Context is already 4096. Keep `--cache-ram 1024` (the 8 GB default filled swap).
5. Official Raspberry Pi RTC battery (J5): after a power cut with no internet the clock restarts at the last saved time.

## Leave alone

- The hotspot firewall stays restrictive (web, DNS, and DHCP only on the Wi-Fi AP). The admin bot may be reached on Tailscale and at `/admin` on port 80. Keep password login, lockout, and Confirm cards.
- Do not invent doses, powder charges, or mushroom identifications.
- Do not delete a ZIM unless the owner says yes in the current chat.
- Put large new files on the SSD. Refuse a download that would leave under 1 GB free on the disk that would hold it.
- Ask stays at 5 passages, 800-token answers, and the longer excerpt window. Keep the Quick reference cards (they lead the answer).
