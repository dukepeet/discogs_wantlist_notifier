#!/usr/bin/env python3
"""
Checks a Discogs wantlist for newly released versions (reissues, repress, etc.)
of masters the user already wants, and for copies of any regular pressing listed
under a price limit, and emails a summary of anything new.

State (previously seen release versions per master) is persisted in state.json
so only *new* versions trigger a notification.
"""
from __future__ import annotations

import json
import os
import smtplib
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.mime.text import MIMEText
from pathlib import Path

import requests

DISCOGS_API = "https://api.discogs.com"
STATE_DIR = Path(os.environ.get("STATE_DIR", Path(__file__).resolve().parent.parent))
STATE_PATH = STATE_DIR / "state.json"
STATE_READABLE_PATH = STATE_DIR / "state_readable.md"
REQUEST_DELAY_SECONDS = 1.1  # keep well under Discogs' 60 req/min authenticated limit
PER_PAGE = 100
# Pressings with one of these are only priced if they are on the wantlist themselves.
SKIPPED_DESCRIPTIONS = frozenset(
    {"unofficial release", "partially unofficial", "test pressing", "mispress"}
)


def env(name: str, required: bool = True, default: str | None = None) -> str | None:
    # An unset GitHub Actions secret still sets the env var, just to "" --
    # treat that the same as truly unset so defaults actually apply.
    value = os.environ.get(name) or default
    if required and not value:
        print(f"ERROR: missing required environment variable {name}", file=sys.stderr)
        sys.exit(1)
    return value


@dataclass
class WantlistItem:
    release_id: int
    master_id: int
    title: str
    artists: str
    formats: frozenset[str]

    @property
    def url(self) -> str:
        return f"https://www.discogs.com/release/{self.release_id}"


@dataclass
class Version:
    release_id: int
    title: str
    format: str
    major_formats: frozenset[str]
    country: str
    released: str

    @property
    def url(self) -> str:
        return f"https://www.discogs.com/release/{self.release_id}"

    def matches_formats(self, wanted_formats: frozenset[str]) -> bool:
        if not wanted_formats:
            return True
        return bool({f.lower() for f in self.major_formats} & wanted_formats)

    @property
    def details(self) -> str:
        parts = [", ".join(sorted(self.major_formats)), self.format, self.country, self.released]
        return " / ".join(p for p in parts if p)

    @property
    def looks_regular(self) -> bool:
        return not SKIPPED_DESCRIPTIONS & {d.strip().lower() for d in self.format.split(",")}


class DiscogsClient:
    def __init__(self, token: str, user_agent: str):
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Discogs token={token}",
                "User-Agent": user_agent,
            }
        )

    def _get(self, url: str, params: dict | None = None) -> dict:
        for attempt in range(5):
            # Errors must not name the URL: it holds the release or master id, and
            # this repo's Actions logs are public.
            try:
                resp = self.session.get(url, params=params)
            except requests.RequestException as e:
                raise RuntimeError(f"Request to Discogs failed ({type(e).__name__})") from None
            if resp.status_code == 429:
                wait = int(resp.headers.get("Retry-After", "10"))
                print(f"Rate limited, waiting {wait}s...", file=sys.stderr)
                time.sleep(wait)
                continue
            if resp.status_code >= 400:
                raise requests.HTTPError(f"Discogs answered HTTP {resp.status_code}", response=resp)
            time.sleep(REQUEST_DELAY_SECONDS)
            return resp.json()
        raise RuntimeError("Discogs kept rate-limiting; gave up after retries")

    def get_wantlist(self, username: str) -> list[WantlistItem]:
        items: list[WantlistItem] = []
        page = 1
        while True:
            data = self._get(
                f"{DISCOGS_API}/users/{username}/wants",
                params={"page": page, "per_page": PER_PAGE},
            )
            for want in data.get("wants", []):
                info = want.get("basic_information", {})
                artists = ", ".join(a.get("name", "") for a in info.get("artists", []))
                formats = frozenset(
                    f.get("name", "") for f in info.get("formats", []) if f.get("name")
                )
                items.append(
                    WantlistItem(
                        release_id=info.get("id"),
                        master_id=info.get("master_id") or 0,
                        title=info.get("title", "Unknown title"),
                        artists=artists,
                        formats=formats,
                    )
                )
            pagination = data.get("pagination", {})
            if page >= pagination.get("pages", 1):
                break
            page += 1
        return items

    def get_master_versions(self, master_id: int) -> list[Version]:
        versions: list[Version] = []
        page = 1
        while True:
            data = self._get(
                f"{DISCOGS_API}/masters/{master_id}/versions",
                params={"page": page, "per_page": PER_PAGE},
            )
            for v in data.get("versions", []):
                versions.append(
                    Version(
                        release_id=v.get("id"),
                        title=v.get("title", ""),
                        format=v.get("format", ""),
                        major_formats=frozenset(v.get("major_formats", [])),
                        country=v.get("country", ""),
                        released=v.get("released", ""),
                    )
                )
            pagination = data.get("pagination", {})
            if page >= pagination.get("pages", 1):
                break
            page += 1
        return versions

    def get_marketplace_stats(self, release_id: int, currency: str = "EUR") -> dict:
        return self._get(
            f"{DISCOGS_API}/marketplace/stats/{release_id}",
            params={"curr_abbr": currency},
        )

    def get_release_descriptions(self, release_id: int) -> set[str]:
        data = self._get(f"{DISCOGS_API}/releases/{release_id}")
        return {
            d.lower() for f in data.get("formats") or [] for d in f.get("descriptions") or []
        }


def load_state() -> dict:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"known_versions": {}}


def save_state(state: dict) -> None:
    STATE_PATH.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")


def list_wanted_albums(wantlist: list[WantlistItem]) -> list[str]:
    """One line per album, however many of its pressings are on the wantlist."""
    albums: dict[str, tuple[WantlistItem, set[str]]] = {}
    for item in wantlist:
        page = f"master/{item.master_id}" if item.master_id else f"release/{item.release_id}"
        # "All Media" is how Discogs describes a set as a whole, not a format.
        albums.setdefault(page, (item, set()))[1].update(item.formats - {"All Media"})
    return [
        f"- [{item.artists} - {item.title}](https://www.discogs.com/{page}) "
        f"({', '.join(sorted(formats))})"
        for page, (item, formats) in sorted(
            albums.items(),
            key=lambda kv: (kv[1][0].artists.casefold(), kv[1][0].title.casefold()),
        )
    ]


def write_readable_state(
    username: str,
    wantlist: list[WantlistItem],
    master_entries: list[tuple[WantlistItem, list[Version]]],
    standalone_items: list[WantlistItem],
    discovered_versions: dict,
    current_release_ids: set[int],
    marketplace_flagged: dict[int, dict],
    price_limit: float,
) -> None:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    wanted_albums = list_wanted_albums(wantlist)
    lines = [
        "# Discogs wantlist notifier - current record",
        "",
        f"Wantlist: https://www.discogs.com/wantlist?user={username}",
        "",
        f"Generated {now}. Regenerated on every run; edits here are not preserved.",
        "",
        f"## Wanted albums ({len(wanted_albums)})",
        "",
        *wanted_albums,
        "",
        f"## Tracked masters ({len(master_entries)})",
        "",
    ]

    for item, versions in sorted(master_entries, key=lambda pair: (pair[0].artists, pair[0].title)):
        lines.append(f"### {item.artists} - {item.title}")
        lines.append(f"Master: https://www.discogs.com/master/{item.master_id}")
        lines.append("")
        for v in sorted(versions, key=lambda v: v.released or ""):
            lines.append(f"- {v.title} ({v.details}) -> {v.url}")
        lines.append("")

    lines.append(f"## Items with no master release yet ({len(standalone_items)})")
    lines.append("")
    if standalone_items:
        for item in sorted(standalone_items, key=lambda i: (i.artists, i.title)):
            lines.append(f"- {item.artists} - {item.title} -> {item.url}")
    else:
        lines.append("(none)")
    lines.append("")

    not_wantlisted = sum(1 for rid in discovered_versions if int(rid) not in current_release_ids)
    lines.append(
        f"## All versions ever discovered ({len(discovered_versions)}, "
        f"{not_wantlisted} not yet on your wantlist)"
    )
    lines.append("")
    if discovered_versions:
        records = sorted(
            discovered_versions.items(),
            key=lambda kv: kv[1].get("discovered_date", ""),
            reverse=True,
        )
        for release_id, rec in records:
            wantlisted = "Yes" if int(release_id) in current_release_ids else "No"
            details = " / ".join(
                p for p in [rec.get("format"), rec.get("country"), rec.get("released")] if p
            )
            url = f"https://www.discogs.com/release/{release_id}"
            lines.append(
                f"- [{rec.get('discovered_date', '?')}] {rec.get('artists')} - {rec.get('title')} "
                f"({details}) -> {url} | Wantlisted: {wantlisted}"
            )
    else:
        lines.append("(none found yet)")
    lines.append("")

    lines.append(
        f"## Marketplace listings currently under EUR {price_limit:.2f} ({len(marketplace_flagged)})"
    )
    lines.append(
        "Prices are the listed price only, excluding shipping -- check the actual "
        "listing before buying."
    )
    lines.append("")
    if marketplace_flagged:
        for release_id, info in sorted(marketplace_flagged.items(), key=lambda kv: kv[1]["price"]):
            url = f"https://www.discogs.com/sell/release/{release_id}"
            lines.append(
                f"- {info['label']}: EUR {info['price']:.2f} "
                f"({info['num_for_sale']} for sale) -> {url}"
            )
    else:
        lines.append("(none right now)")
    lines.append("")

    STATE_READABLE_PATH.write_text("\n".join(lines), encoding="utf-8")


def record_discoveries(state: dict, item: WantlistItem, versions: list[Version], today: str) -> None:
    discovered: dict = state.setdefault("discovered_versions", {})
    for v in versions:
        discovered.setdefault(
            str(v.release_id),
            {
                "master_id": item.master_id,
                "artists": item.artists,
                "title": v.title or item.title,
                "format": ", ".join(sorted(v.major_formats)) or v.format,
                "country": v.country,
                "released": v.released,
                "discovered_date": today,
            },
        )


def send_email(subject: str, body: str) -> None:
    smtp_host = env("SMTP_HOST")
    smtp_port = int(env("SMTP_PORT", default="587"))
    smtp_user = env("SMTP_USER")
    smtp_pass = env("SMTP_PASS")
    email_from = env("EMAIL_FROM", required=False, default=smtp_user)
    email_to = env("EMAIL_TO", required=False, default=email_from)

    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = email_from
    msg["To"] = email_to

    with smtplib.SMTP(smtp_host, smtp_port) as server:
        server.starttls()
        server.login(smtp_user, smtp_pass)
        server.sendmail(email_from, [email_to], msg.as_string())
    print("Notification email sent.")


def main() -> None:
    if os.environ.get("TEST_EMAIL") == "1":
        send_email(
            subject="Discogs wantlist notifier: test email",
            body="This is a test email to confirm SMTP delivery is working.",
        )
        return

    token = env("DISCOGS_TOKEN")
    username = env("DISCOGS_USERNAME")
    user_agent = env(
        "DISCOGS_USER_AGENT", required=False, default="DiscogsWantlistNotifier/1.0"
    )

    client = DiscogsClient(token, user_agent)
    state = load_state()
    known_versions: dict = state.setdefault("known_versions", {})
    previously_standalone = set(state.setdefault("standalone_release_ids", []))

    print(f"Fetching wantlist for {username}...")
    wantlist = client.get_wantlist(username)
    print(f"Found {len(wantlist)} wantlist items.")

    masters_to_check: dict[int, WantlistItem] = {}
    masters_wanted_formats: dict[int, set[str]] = {}
    for item in wantlist:
        if not item.master_id:
            continue
        masters_to_check.setdefault(item.master_id, item)
        masters_wanted_formats.setdefault(item.master_id, set()).update(
            f.lower() for f in item.formats
        )
    standalone_items = [item for item in wantlist if not item.master_id]
    print(
        f"{len(masters_to_check)} item(s) belong to a master release, "
        f"{len(standalone_items)} item(s) currently have no master release."
    )

    new_findings: list[tuple[WantlistItem, list[Version]]] = []
    all_master_entries: list[tuple[WantlistItem, list[Version]]] = []

    for i, (master_id, item) in enumerate(masters_to_check.items(), start=1):
        print(f"[{i}/{len(masters_to_check)}] Checking master...")
        wanted_formats = frozenset(masters_wanted_formats.get(master_id, set()))
        all_versions = client.get_master_versions(master_id)
        versions = [v for v in all_versions if v.matches_formats(wanted_formats)]
        if wanted_formats and len(versions) < len(all_versions):
            print(
                f"    Filtering to wantlisted format(s) {sorted(wanted_formats)}; "
                f"ignoring {len(all_versions) - len(versions)} version(s) in other format(s)."
            )
        all_master_entries.append((item, versions))
        current_ids = {v.release_id for v in versions}

        key = str(master_id)
        previously_known = set(known_versions.get(key, []))

        # If this release had no master release last run, Discogs has just grouped
        # it with other version(s) for the first time -- that's news, so notify
        # with the full version list instead of silently baselining it.
        newly_gained_master = item.release_id in previously_standalone

        if key not in known_versions:
            if newly_gained_master:
                new_findings.append((item, versions))
            known_versions[key] = sorted(current_ids)
            continue

        new_ids = current_ids - previously_known
        if new_ids:
            new_versions = [v for v in versions if v.release_id in new_ids]
            new_findings.append((item, new_versions))
            known_versions[key] = sorted(current_ids | previously_known)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    for item, versions in new_findings:
        record_discoveries(state, item, versions, today)

    price_limit = float(env("MARKETPLACE_PRICE_LIMIT_EUR"))
    previously_flagged = set(state.setdefault("marketplace_flagged_release_ids", []))
    currently_flagged: dict[int, dict] = {}
    current_release_ids = {item.release_id for item in wantlist}

    # Any pressing will do, so price every regular one in a wanted format, not only
    # those on the wantlist.
    to_price = {item.release_id: f"{item.artists} - {item.title}" for item in wantlist}
    for item, versions in all_master_entries:
        for v in versions:
            if v.release_id in current_release_ids or v.looks_regular:
                to_price[v.release_id] = f"{item.artists} - {item.title} ({v.details})"

    print(
        f"Checking marketplace availability for {len(to_price)} pressing(s) of "
        f"{len(wantlist)} wantlist item(s) (limit: EUR {price_limit:.2f})..."
    )
    for release_id, label in to_price.items():
        try:
            stats = client.get_marketplace_stats(release_id)
            lowest = stats.get("lowest_price")
            num_for_sale = stats.get("num_for_sale") or 0
            if not lowest or num_for_sale == 0:
                continue
            price = lowest.get("value")
            if price is None or price > price_limit:
                continue
            # The versions list describes only the first part of a multi-part release,
            # so a bootleg can look regular there. The release itself has it all.
            if (
                release_id not in current_release_ids
                and SKIPPED_DESCRIPTIONS & client.get_release_descriptions(release_id)
            ):
                continue
        except requests.HTTPError as e:
            print(f"    Could not check one pressing: {e}", file=sys.stderr)
            continue
        currently_flagged[release_id] = {
            "label": label,
            "price": price,
            "num_for_sale": num_for_sale,
        }

    new_marketplace_alerts = {
        rid: info for rid, info in currently_flagged.items() if rid not in previously_flagged
    }
    state["marketplace_flagged_release_ids"] = sorted(currently_flagged.keys())
    print(
        f"{len(currently_flagged)} pressing(s) currently listed under EUR {price_limit:.2f}, "
        f"{len(new_marketplace_alerts)} new since last run."
    )

    state["standalone_release_ids"] = sorted({item.release_id for item in standalone_items})
    save_state(state)
    write_readable_state(
        username,
        wantlist,
        all_master_entries,
        standalone_items,
        state.get("discovered_versions", {}),
        current_release_ids,
        currently_flagged,
        price_limit,
    )

    lines: list[str] = []
    if new_findings:
        lines.append("New versions/reissues found for items on your Discogs wantlist:")
        lines.append("")
        for item, versions in new_findings:
            lines.append(f"{item.artists} - {item.title}")
            for v in versions:
                lines.append(f"  - {v.title} ({v.details}) -> {v.url}")
            lines.append("")

    if new_marketplace_alerts:
        lines.append(f"New marketplace listings under EUR {price_limit:.2f} (listed price, excl. shipping):")
        lines.append("")
        for release_id, info in sorted(
            new_marketplace_alerts.items(), key=lambda kv: (kv[1]["label"], kv[1]["price"])
        ):
            url = f"https://www.discogs.com/sell/release/{release_id}"
            lines.append(
                f"  - {info['label']}: from EUR {info['price']:.2f} "
                f"({info['num_for_sale']} for sale) -> {url}"
            )
        lines.append("")

    if not lines:
        print("No new versions or marketplace alerts found.")
        return

    body = "\n".join(lines)
    # Counts only: this repo's Actions logs are public. The details go in the email.
    print(
        f"Emailing {sum(len(v) for _, v in new_findings)} new version(s) and "
        f"{len(new_marketplace_alerts)} marketplace alert(s)."
    )

    subject_parts = []
    if new_findings:
        subject_parts.append(f"{sum(len(v) for _, v in new_findings)} new version(s)")
    if new_marketplace_alerts:
        subject_parts.append(f"{len(new_marketplace_alerts)} listing(s) under EUR {price_limit:.0f}")

    send_email(
        subject=f"Discogs wantlist: {', '.join(subject_parts)}",
        body=body,
    )


if __name__ == "__main__":
    main()
