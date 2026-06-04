#!/usr/bin/env python3
"""
mist_to_librenms.py
-------------------
Fetches Access Points from selected Mist sites and registers them in LibreNMS
as ping-only devices (SNMP disabled).

The script prompts for all credentials/URLs at startup, and will automatically
install the `requests` package if it isn't already available.

Devices are registered in LibreNMS by IP address; the Mist AP name is
written to the sysName and display fields so it still shows up nicely
in the LibreNMS UI.

Usage:
    python mist_to_librenms.py                # interactive, asks for everything
    python mist_to_librenms.py --dry-run      # preview only, nothing is pushed
    python mist_to_librenms.py --all-sites    # skip the site picker
"""

from __future__ import annotations

import argparse
import getpass
import subprocess
import sys
from typing import Any


# ---------------------------------------------------------------------------
# Dependency bootstrap: auto-install `requests` if missing
# ---------------------------------------------------------------------------

def _ensure_requests() -> None:
    try:
        import requests  # noqa: F401
        return
    except ImportError:
        pass

    print("The 'requests' package is not installed. Installing now...")
    # Try a normal pip install first, then fall back to --break-system-packages
    # for PEP 668-managed Python installs (Debian/Ubuntu, newer macOS).
    cmds = [
        [sys.executable, "-m", "pip", "install", "--quiet", "requests"],
        [sys.executable, "-m", "pip", "install", "--quiet", "--user", "requests"],
        [sys.executable, "-m", "pip", "install", "--quiet",
         "--break-system-packages", "requests"],
    ]
    last_err: Exception | None = None
    for cmd in cmds:
        try:
            subprocess.check_call(cmd)
            break
        except subprocess.CalledProcessError as e:
            last_err = e
    else:
        print(f"ERROR: could not install 'requests' automatically: {last_err}",
              file=sys.stderr)
        print("Please install it manually:  pip install requests", file=sys.stderr)
        sys.exit(1)

    try:
        import requests  # noqa: F401
    except ImportError:
        print("ERROR: 'requests' still not importable after install.", file=sys.stderr)
        sys.exit(1)


_ensure_requests()

import requests  # noqa: E402  (imported after bootstrap)


# ---------------------------------------------------------------------------
# Runtime config (filled in by prompt_config)
# ---------------------------------------------------------------------------

CONFIG: dict[str, Any] = {
    "mist_base_url": "https://api.eu.mist.com",
    "mist_token": "",
    "mist_org_id": "",
    "librenms_url": "",
    "librenms_token": "",
    "verify_tls": True,
}

REQUEST_TIMEOUT = 30  # seconds


# ---------------------------------------------------------------------------
# Prompting
# ---------------------------------------------------------------------------

def _prompt(label: str, *, default: str | None = None, secret: bool = False,
            required: bool = True) -> str:
    hint = f" [{default}]" if default else ""
    while True:
        if secret:
            value = getpass.getpass(f"{label}{hint}: ").strip()
        else:
            value = input(f"{label}{hint}: ").strip()
        if not value and default is not None:
            return default
        if value or not required:
            return value
        print("  This value is required, please try again.")


def prompt_config() -> None:
    print("=== Mist -> LibreNMS configuration ===")
    print("(Press Enter to accept the default shown in [brackets].)\n")

    CONFIG["mist_base_url"] = _prompt(
        "Mist API base URL",
        default="https://api.eu.mist.com",
    ).rstrip("/")
    CONFIG["mist_token"] = _prompt("Mist API token", secret=True)
    CONFIG["mist_org_id"] = _prompt("Mist organisation ID (UUID)")

    librenms_url = _prompt("LibreNMS base URL (e.g. https://librenms.example.com)")
    CONFIG["librenms_url"] = librenms_url.rstrip("/")
    CONFIG["librenms_token"] = _prompt("LibreNMS API token", secret=True)

    verify = _prompt(
        "Verify TLS certificate on LibreNMS? (y/n)",
        default="y",
        required=False,
    ).lower()
    CONFIG["verify_tls"] = verify not in {"n", "no", "false", "0"}
    print()


# ---------------------------------------------------------------------------
# Mist API
# ---------------------------------------------------------------------------

def mist_headers() -> dict[str, str]:
    return {
        "Authorization": f"Token {CONFIG['mist_token']}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def mist_get(path: str, params: dict[str, Any] | None = None) -> Any:
    url = f"{CONFIG['mist_base_url']}{path}"
    r = requests.get(url, headers=mist_headers(), params=params,
                     timeout=REQUEST_TIMEOUT)
    if not r.ok:
        print(f"ERROR: Mist API {r.status_code} on GET {url}: {r.text}",
              file=sys.stderr)
        sys.exit(1)
    return r.json()


def list_sites() -> list[dict[str, Any]]:
    sites = mist_get(f"/api/v1/orgs/{CONFIG['mist_org_id']}/sites")
    return sorted(sites, key=lambda s: s.get("name", "").lower())


def list_aps_for_site(site_id: str) -> list[dict[str, Any]]:
    """
    Returns APs with at least `name` and `ip` populated.
    Uses /stats/devices because the live DHCP IP only lives there.
    """
    stats = mist_get(
        f"/api/v1/sites/{site_id}/stats/devices",
        params={"type": "ap", "limit": 1000},
    )
    aps: list[dict[str, Any]] = []
    for dev in stats:
        if dev.get("type") != "ap":
            continue
        name = dev.get("name") or dev.get("hostname") or dev.get("mac")
        ip = dev.get("ip") or dev.get("ip_config", {}).get("ip")
        aps.append(
            {
                "name": name,
                "ip": ip,
                "mac": dev.get("mac"),
                "model": dev.get("model"),
                "status": dev.get("status"),
            }
        )
    return aps


# ---------------------------------------------------------------------------
# LibreNMS API
# ---------------------------------------------------------------------------

def librenms_headers() -> dict[str, str]:
    return {
        "X-Auth-Token": CONFIG["librenms_token"],
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def librenms_device_exists(hostname: str) -> bool:
    url = f"{CONFIG['librenms_url']}/api/v0/devices/{hostname}"
    r = requests.get(url, headers=librenms_headers(),
                     timeout=REQUEST_TIMEOUT, verify=CONFIG["verify_tls"])
    if r.status_code == 200:
        return True
    if r.status_code == 404:
        return False
    print(f"  ! LibreNMS lookup for {hostname} returned "
          f"{r.status_code}: {r.text}")
    return False


def librenms_set_type(hostname: str, device_type: str) -> tuple[bool, str]:
    """
    PATCH the `type` (Device Type) column on an existing LibreNMS device.

    The POST /devices endpoint silently ignores `type` on some LibreNMS
    versions, so we do this explicit PATCH after creation to be certain
    the Device Type column is filled in.
    """
    url = f"{CONFIG['librenms_url']}/api/v0/devices/{hostname}"
    payload = {"field": "type", "data": device_type}
    r = requests.patch(url, headers=librenms_headers(), json=payload,
                       timeout=REQUEST_TIMEOUT, verify=CONFIG["verify_tls"])
    if r.ok:
        return True, "type set"
    try:
        body = r.json()
    except ValueError:
        body = {"message": r.text}
    return False, f"HTTP {r.status_code}: {body.get('message', r.text)}"


def librenms_add_ping_only(ip: str, ap_name: str) -> tuple[bool, str]:
    """
    Add a device to LibreNMS with SNMP disabled (ping-only).

    The IP address is used as the `hostname` (i.e. LibreNMS will poll by IP);
    the Mist AP name is written to `sysName` and `display` so the UI still
    shows the human-readable name. After successful creation, the device's
    `type` column is set to "wireless" via PATCH.
    """
    payload = {
        "hostname": ip,              # LibreNMS polls by IP
        "display": ap_name,          # pretty name in the UI
        "sysName": ap_name,          # name stored in sysName
        "snmp_disable": True,        # <- the key bit: ping-only
        "hardware": "Access Point",
        "os": "ping",
        "type": "wireless",          # Device Type column (POST may ignore this)
        "force_add": True,
    }
    url = f"{CONFIG['librenms_url']}/api/v0/devices"
    r = requests.post(url, headers=librenms_headers(), json=payload,
                      timeout=REQUEST_TIMEOUT, verify=CONFIG["verify_tls"])
    if not r.ok:
        try:
            body = r.json()
        except ValueError:
            body = {"message": r.text}
        return False, f"HTTP {r.status_code}: {body.get('message', r.text)}"

    create_msg = r.json().get("message", "added")

    # Force-set the Device Type column to "wireless" via PATCH, so it's
    # filled in even on LibreNMS versions that ignore `type` in POST.
    ok, type_msg = librenms_set_type(ip, "wireless")
    if not ok:
        return True, f"{create_msg}; type=wireless NOT set ({type_msg})"
    return True, f"{create_msg}; type=wireless"


# ---------------------------------------------------------------------------
# Interactive site picker
# ---------------------------------------------------------------------------

def pick_sites(sites: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not sites:
        print("ERROR: No sites found in this Mist organisation.", file=sys.stderr)
        sys.exit(1)

    print("\nAvailable Mist sites:")
    for idx, site in enumerate(sites, start=1):
        print(f"  [{idx:>3}] {site.get('name'):40s}  {site.get('id')}")

    print(
        "\nEnter site numbers separated by commas (e.g. 1,3,5), "
        "a range (e.g. 2-6), 'all' for every site, or 'q' to quit."
    )
    while True:
        raw = input("Selection> ").strip().lower()
        if raw in {"q", "quit", "exit"}:
            sys.exit(0)
        if raw == "all":
            return sites

        picked: set[int] = set()
        ok = True
        for token in (t.strip() for t in raw.split(",") if t.strip()):
            if "-" in token:
                try:
                    a, b = (int(x) for x in token.split("-", 1))
                    picked.update(range(a, b + 1))
                except ValueError:
                    ok = False
                    break
            else:
                try:
                    picked.add(int(token))
                except ValueError:
                    ok = False
                    break

        if not ok or not picked or any(n < 1 or n > len(sites) for n in picked):
            print("  Invalid selection, try again.")
            continue

        return [sites[n - 1] for n in sorted(picked)]


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show the APs that would be added, but don't call LibreNMS.",
    )
    parser.add_argument(
        "--all-sites",
        action="store_true",
        help="Skip the site picker and use every site in the org.",
    )
    args = parser.parse_args()

    prompt_config()

    print(f"Mist endpoint : {CONFIG['mist_base_url']}")
    print(f"Mist org      : {CONFIG['mist_org_id']}")
    print(f"LibreNMS      : {CONFIG['librenms_url']}")

    sites = list_sites()
    print(f"Found {len(sites)} site(s) in org.")

    selected = sites if args.all_sites else pick_sites(sites)
    print(f"\nSelected {len(selected)} site(s): "
          + ", ".join(s["name"] for s in selected))

    # --- Collect APs -------------------------------------------------------
    all_aps: list[dict[str, Any]] = []
    for site in selected:
        print(f"\n> Querying APs for site '{site['name']}' ({site['id']})...")
        aps = list_aps_for_site(site["id"])
        print(f"  {len(aps)} AP(s) found.")
        for ap in aps:
            ap["site_name"] = site["name"]
            all_aps.append(ap)

    if not all_aps:
        print("\nNo access points to process. Done.")
        return

    # --- Report ------------------------------------------------------------
    print("\n--- Access Points to register ---")
    print(f"{'Site':<25} {'Name':<30} {'IP':<18} {'MAC':<18} {'Model':<12}")
    print("-" * 103)
    for ap in all_aps:
        print(
            f"{ap.get('site_name',''):<25} "
            f"{str(ap.get('name') or ''):<30} "
            f"{str(ap.get('ip') or ''):<18} "
            f"{str(ap.get('mac') or ''):<18} "
            f"{str(ap.get('model') or ''):<12}"
        )

    if args.dry_run:
        print("\n--dry-run set; not pushing to LibreNMS.")
        return

    # --- Push to LibreNMS --------------------------------------------------
    print("\n--- Pushing to LibreNMS (ping-only, by IP) ---")
    added = skipped = failed = 0
    for ap in all_aps:
        ap_name = ap.get("name") or ap.get("mac") or "unknown-ap"
        ip = ap.get("ip")

        if not ip:
            print(f"  x {ap_name}: no IP address reported by Mist, skipping.")
            skipped += 1
            continue

        if librenms_device_exists(ip):
            print(f"  = {ip} ({ap_name}): already exists in LibreNMS, skipping.")
            skipped += 1
            continue

        ok, msg = librenms_add_ping_only(ip=ip, ap_name=ap_name)
        if ok:
            print(f"  + {ip} ({ap_name}): {msg}")
            added += 1
        else:
            print(f"  ! {ip} ({ap_name}): {msg}")
            failed += 1

    print("\nSummary:")
    print(f"  added   : {added}")
    print(f"  skipped : {skipped}")
    print(f"  failed  : {failed}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nAborted.", file=sys.stderr)
        sys.exit(130)
