# mist-to-librenms

Pulls Access Points from one or more Juniper Mist sites and registers them in LibreNMS as **ping-only** devices (SNMP disabled).

Useful because Mist APs don't expose SNMP — this script gives you basic up/down visibility and availability graphs for them in LibreNMS without having to add each one by hand.

## What it does

For every selected Mist site the script fetches the APs (name + IP) and adds them to LibreNMS by IP address. The Mist AP name is written to `sysName` and `display` so the UI still shows the friendly name. Devices are added with `snmp_disable=true`, `os=ping`, `type=wireless`.

On every run it will:

1. Auto-install the `requests` package if it isn't already available.
2. Prompt for all Mist + LibreNMS credentials/URLs.
3. List every site in your Mist org and let you pick one or more.
4. Fetch the APs for each selected site.
5. Print a summary table of what will be added.
6. POST each AP to LibreNMS (skipping any that already exist by IP).

APs without a reported IP (e.g. offline APs) are skipped with a message. Existing devices are detected and skipped, so it's safe to re-run.

## Requirements

- Python 3.9+
- Network reachability to:
  - Mist cloud (default: `https://api.eu.mist.com`)
  - Your LibreNMS instance
- A Mist API token with read access to the org
- The Mist organisation ID (UUID)
- A LibreNMS API token with write access to `/api/v0/devices`

The `requests` package is installed automatically; nothing else to install.

## Usage

```bash
python3 mist_to_librenms.py                # interactive
python3 mist_to_librenms.py --dry-run      # preview only, nothing is pushed
python3 mist_to_librenms.py --all-sites    # skip the site picker
```

Tokens are read with `getpass`, so they are **not** echoed to the screen or stored in shell history.

### Site selection syntax

After the site list appears:

| Input | Meaning |
|-------|---------|
| `3` | just site #3 |
| `1,4,7` | sites 1, 4 and 7 |
| `2-6` | sites 2 through 6 (inclusive) |
| `1,3-5,9` | mix of lists and ranges |
| `all` | every site in the org |
| `q` | quit without doing anything |

## How to get the required IDs / tokens

**Mist API token** — Mist dashboard → top-right user menu → *My Account* → *API Tokens* → *Create Token*. Copy the token value immediately (shown only once).

**Mist Organisation ID** — Mist dashboard → *Organization* → *Settings*. The Org ID is shown at the top of the page (UUID format).

**Mist API base URL** — pick the region your org lives in:

| Region | URL |
|--------|-----|
| EU (default) | `https://api.eu.mist.com` |
| Global / US | `https://api.mist.com` |
| APAC | `https://api.ac2.mist.com` |
| Gov | `https://api.gc1.mist.com` |

**LibreNMS API token** — LibreNMS UI → user icon → *API* → *API Access* → *Create API access token*.

**LibreNMS base URL** — whatever URL you use in the browser, without a trailing slash (e.g. `https://librenms.whatever.com`).

## What gets sent to LibreNMS

For every AP that doesn't already exist, the script POSTs to `<LIBRENMS_URL>/api/v0/devices` with:

```json
{
  "hostname": "<AP IP address>",
  "display":  "<Mist AP name>",
  "sysName":  "<Mist AP name>",
  "snmp_disable": true,
  "hardware":     "Access Point",
  "os":           "ping",
  "type":         "wireless",
  "force_add":    true
}
```

Immediately after a successful create, the script also issues a PATCH:

```
PATCH <LIBRENMS_URL>/api/v0/devices/<ip>
body: { "field": "type", "data": "wireless" }
```

This guarantees the Device Type column shows *wireless* even on LibreNMS versions that ignore the `type` field in the POST body.

- `hostname` is the IP address, so LibreNMS polls by IP (no DNS dependency).
- `sysName` holds the Mist AP name.
- `display` mirrors `sysName` so the UI shows the friendly name instead of just the IP.
- `snmp_disable=true` + `os=ping` makes LibreNMS treat the device as ping-only.
- `force_add=true` skips the initial ICMP pre-check at add time, useful if the AP is briefly offline when you run the script.

## Safe to re-run?

Yes. Before adding each AP, the script does a `GET /api/v0/devices/<ip>` and skips the device if it already exists.

## Troubleshooting

**`Mist API 401` on the first call** — token is wrong, expired, or for the wrong region. Verify the token and that the base URL matches the region where the org actually lives.

**`Mist API 403`** — the token's user/role lacks read access to the org or its sites.

**`HTTP 500 device already exists`** — rare race where another process just added it. Re-run; it'll be skipped.

**TLS errors against LibreNMS (self-signed cert)** — at the *Verify TLS certificate?* prompt, answer `n`.

**`externally managed environment` during pip install** — the script auto-retries with `--break-system-packages`, so this should resolve itself. If it doesn't, install requests manually:

```bash
pip install --user requests
```

## Files

| File | Purpose |
|------|---------|
| `mist_to_librenms.py` | The script. |
| `HOWTO.txt` | Original how-to (same content as this README, plain text). |
| `README.md` | This file. |
