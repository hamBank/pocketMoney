"""One-off importer for the previous chore app's plain-text export
(see backend/legacy_import.py for the parser).

Dry-run by default — prints exactly what would be created and does not
touch the database. Pass --commit to actually write.

For every distinct chore name found in an "earned" entry, get-or-creates
a real Chore row (schedule=none, claim_mode=per_user — the same defaults
the "New chore" form uses — so they show up in Manage Chores for you to
review and tune schedules/claim modes/assignees afterward) using the
value from that export. Every "earned" entry then becomes an approved
claim tied to that chore (kind=chore) plus its matching claim_payout
transaction. "Expired" entries are skipped (nothing was earned).
"Incomplete" entries (a name with no value or status at all) are always
skipped and reported — never guessed at. Pass --no-create-chores to
fall back to the old behaviour: ad-hoc claims only (kind=adhoc), no
Chore rows touched at all.

If the same chore name shows a different value on different days, that's
flagged rather than silently picking one — each entry's own value is
still used for its own claim either way; only the *new chore's* value
(which one it's initialized with) is ambiguous in that case.

--user-email and --admin-email are optional. The claim/transaction
user_id is a required foreign key (every dollar has to belong to
somebody — see DATA_MODEL.md), so if you don't want to attribute
entries to a real person yet, omit both and everything is imported
against a single auto-created placeholder user (PLACEHOLDER_EMAIL
below), which also stands in as the historical approver. Once you've
invited real family members (Users tab → invite), move it onto them with
--reassign, run against the same export file:

    python scripts/import_legacy_claims.py --input export.txt --reassign \\
        --user-email kid@example.com --admin-email parent@example.com \\
        --name-map "Zinnia=other-kid@example.com"          # dry run
    ...same... --commit

Each entry goes to its --name-map user (by its "(*Name)" note) or else
--user-email; --admin-email takes over as approver/creator. Entries
mapped to nobody stay on the placeholder, so you can reassign in several
passes. The placeholder is deactivated once it holds nothing.

If the Google Sheet mirror is on: moved transactions keep their old Tx
IDs, which are below each tab's high-water mark, so the sync won't add
them to an existing tab. After --commit, delete the placeholder's tab
and the tab of every user who received entries, then run
scripts/sync_sheet.py, which recreates and backfills those tabs. This is a
one-time correction to the bootstrap data — not something the app's
normal claim flow ever needs, since claims are otherwise immutable and
the ledger append-only.

Idempotent: chores are matched/reused by exact name; each imported
claim's original_note is tagged "[legacy-import:YYYY-MM-DD:N]" and
re-running (even with --commit) skips any entry whose tag already
exists, so a partial run or accidental re-run can't double-credit or
duplicate chores.

Chore creation runs for every distinct name regardless of whether its
claims still need creating — otherwise re-running this after an older
run (from before --create-chores existed, or with --no-create-chores)
had already imported every claim as kind=adhoc would report chores as
"will be created" but silently create none, since there'd be nothing
left in the claims loop to trigger it. Any such already-imported
adhoc claim whose chore now exists (or is created by this same run)
gets relinked in place — kind=chore, chore_id set, adhoc_name cleared.
This is the one place this script mutates an existing row rather than
only inserting; it only ever touches rows this same script tagged, and
only the chore linkage, never value/timestamps/approval.

Usage:
    # no real users yet — everything goes to one placeholder account
    python scripts/import_legacy_claims.py --input export.txt

    # after reviewing the dry-run output:
    python scripts/import_legacy_claims.py --input export.txt --commit

    # once real accounts exist, attribute properly instead:
    python scripts/import_legacy_claims.py --input export.txt \\
        --user-email kid@example.com --admin-email parent@example.com \\
        --name-map "Zinnia=other-kid@example.com" --commit

Times in the export (and --default-time) are local wall-clock times in
--timezone (default Australia/Canberra, matching SHEET_TIMEZONE's
default); they are converted to UTC before being stored, like every
other timestamp in the database.
"""

import argparse
import pathlib
import sys
from collections import defaultdict
from datetime import datetime, time
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from sqlmodel import Session, select  # noqa: E402

from backend.models import (  # noqa: E402
    Chore,
    ClaimKind,
    ClaimMode,
    ClaimStatus,
    ScheduleKind,
    Claim,
    Transaction,
    TransactionType,
    User,
)
from backend.database import engine  # noqa: E402
from backend.legacy_import import local_to_utc, parse_legacy_export  # noqa: E402

PLACEHOLDER_EMAIL = "unassigned@legacy-import.local"
DEFAULT_TIMEZONE = "Australia/Canberra"


def tag_for(entry, index: int) -> str:
    return f"[legacy-import:{entry.date.isoformat()}:{index}]"


def parse_name_map(pairs: list[str]) -> dict[str, str]:
    mapping = {}
    for pair in pairs:
        name, _, email = pair.partition("=")
        if not email:
            raise SystemExit(f"--name-map expects NAME=email, got {pair!r}")
        mapping[name.strip()] = email.strip().lower()
    return mapping


def representative_values(earned: list) -> dict[str, int]:
    """One value per distinct chore name, for initializing a new Chore.
    Warns (doesn't guess wrong) if a name shows more than one value."""
    values_by_name: dict[str, set[int]] = defaultdict(set)
    for entry in earned:
        values_by_name[entry.chore_name].add(entry.value_cents)
    result = {}
    for name, values in values_by_name.items():
        if len(values) > 1:
            print(
                f"NOTE: {name!r} shows different values across entries {sorted(values)} "
                f"— using the highest for the new chore; each entry keeps its own value."
            )
        result[name] = max(values)
    return result


def reassign(session: Session, planned: list, admin_email: str, find_user, commit: bool) -> None:
    """Move already-imported claims (and their payout transactions) off the
    placeholder user onto each entry's real target, and the placeholder's
    approver/creator role onto --admin-email. Only rows this script tagged
    are touched, and only their user columns — never values or timestamps.
    The placeholder is deactivated once it owns no ledger rows, so it drops
    out of the Users list and the Google Sheet."""
    placeholder = find_user(PLACEHOLDER_EMAIL)
    if placeholder is None:
        raise SystemExit(f"No placeholder user {PLACEHOLDER_EMAIL!r} — nothing to reassign.")
    admin = find_user(admin_email) if admin_email != PLACEHOLDER_EMAIL else None
    if admin is None and all(email == PLACEHOLDER_EMAIL for _, email, *_ in planned):
        raise SystemExit("--reassign needs --user-email and/or --name-map (and usually --admin-email).")

    moves = []  # (entry, claim, target user)
    for entry, target_email, _timestamp, _tag, claim in planned:
        if claim is None:
            print(f"NOT IMPORTED yet, skipping: {entry.date} {entry.chore_name!r}")
            continue
        target = find_user(target_email)
        if claim.user_id == placeholder.id and target.id != placeholder.id:
            moves.append((entry, claim, target))

    print(f"\n{'Date':<12} {'Chore':<20} {'Move to':<32} {'Amount':>8}")
    totals: dict[str, int] = defaultdict(int)
    for entry, claim, target in moves:
        print(f"{entry.date.isoformat():<12} {entry.chore_name:<20} {target.email:<32} "
              f"${claim.approved_value / 100:>6.2f}")
        totals[target.email] += claim.approved_value
    print("\nBalance impact:")
    for email, cents in totals.items():
        print(f"  {email}: +${cents / 100:.2f}")
    if moves:
        print(f"  {PLACEHOLDER_EMAIL}: -${sum(totals.values()) / 100:.2f}")
    if admin is not None:
        print(f"Approver/creator on imported rows and chores: {PLACEHOLDER_EMAIL} -> {admin.email}")

    if not commit:
        print(f"\nDry run only — {len(moves)} claim(s) NOT moved. Pass --commit to apply.")
        return

    for _entry, claim, target in moves:
        claim.user_id = target.id
        session.add(claim)
        for tx in session.exec(select(Transaction).where(Transaction.claim_id == claim.id)).all():
            tx.user_id = target.id
            session.add(tx)

    if admin is not None:
        tagged = select(Claim).where(Claim.original_note.like("[legacy-import:%"))
        for claim in session.exec(tagged).all():
            if claim.submitted_by == placeholder.id:
                claim.submitted_by = admin.id
            if claim.resolved_by == placeholder.id:
                claim.resolved_by = admin.id
            session.add(claim)
            for tx in session.exec(select(Transaction).where(Transaction.claim_id == claim.id)).all():
                if tx.created_by == placeholder.id:
                    tx.created_by = admin.id
                    session.add(tx)
        for chore in session.exec(select(Chore).where(Chore.created_by == placeholder.id)).all():
            chore.created_by = admin.id
            session.add(chore)
    session.flush()

    still_owns = session.exec(select(Transaction).where(Transaction.user_id == placeholder.id)).first()
    if still_owns is None and placeholder.is_active:
        placeholder.is_active = False
        session.add(placeholder)
        print(f"Deactivated {PLACEHOLDER_EMAIL} — it no longer holds any ledger rows.")
    session.commit()
    print(f"\nMoved {len(moves)} claim(s) and their transaction(s).")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", required=True, help="path to the exported text file")
    parser.add_argument(
        "--user-email",
        default=None,
        help=f"default assignee for entries with no name note "
        f"(default: auto-create/use placeholder {PLACEHOLDER_EMAIL!r})",
    )
    parser.add_argument(
        "--admin-email",
        default=None,
        help="who historically approved these, resolved_by (default: same as --user-email)",
    )
    parser.add_argument(
        "--name-map",
        action="append",
        default=[],
        metavar="NAME=email",
        help='map an "(*Name)" note to a specific user, e.g. Zinnia=kid2@example.com (repeatable)',
    )
    parser.add_argument(
        "--default-time",
        default="12:00",
        help="HH:MM used for entries with no explicit 'Checked @time' (default: noon)",
    )
    parser.add_argument(
        "--timezone",
        default=DEFAULT_TIMEZONE,
        help=f"IANA zone the export's times are in, converted to UTC for storage "
        f"(default: {DEFAULT_TIMEZONE})",
    )
    parser.add_argument(
        "--no-create-chores",
        action="store_true",
        help="old behaviour: import as ad-hoc claims only, never create/touch Chore rows",
    )
    parser.add_argument(
        "--reassign",
        action="store_true",
        help=f"move already-imported entries off the placeholder {PLACEHOLDER_EMAIL!r} onto "
        f"--user-email / --name-map (and --admin-email as approver); creates nothing new",
    )
    parser.add_argument("--commit", action="store_true", help="actually write to the database (default: dry run)")
    args = parser.parse_args()

    default_hour, default_minute = (int(x) for x in args.default_time.split(":"))
    name_map = parse_name_map(args.name_map)
    create_chores = not args.no_create_chores
    try:
        tz = ZoneInfo(args.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise SystemExit(f"Unknown --timezone {args.timezone!r} (expected an IANA name like {DEFAULT_TIMEZONE!r})")

    text = pathlib.Path(args.input).read_text()
    entries = parse_legacy_export(text)

    earned = [e for e in entries if e.status == "earned"]
    skipped_expired = [e for e in entries if e.status == "expired"]
    skipped_incomplete = [e for e in entries if e.status == "incomplete"]

    if skipped_incomplete:
        print("INCOMPLETE entries (no value/status — always skipped, review manually):")
        for e in skipped_incomplete:
            print(f"  {e.date} | {e.chore_name!r}")
        print()

    chore_values = representative_values(earned) if create_chores else {}

    user_email = (args.user_email or PLACEHOLDER_EMAIL).lower()
    admin_email = (args.admin_email or user_email).lower()
    creatable = {user_email} if user_email == PLACEHOLDER_EMAIL else set()

    with Session(engine) as session:

        def find_user(email: str) -> User | None:
            return session.exec(select(User).where(User.email == email)).first()

        def find_chore(name: str) -> Chore | None:
            return session.exec(select(Chore).where(Chore.name == name)).first()

        # Read-only pass: figure out what WOULD happen without writing anything,
        # so a dry run really does touch nothing in the database.
        report_cache: dict[str, str] = {}  # email -> display label
        chore_report_cache: dict[str, str] = {}  # chore name -> display label

        def check_email(email: str) -> None:
            if email in report_cache:
                return
            exists = find_user(email) is not None
            if not exists and email not in creatable:
                raise SystemExit(f"No user with email {email!r} — invite them in the app first.")
            report_cache[email] = email if exists else f"{email} (will be created)"

        def check_chore(name: str) -> None:
            if name in chore_report_cache:
                return
            exists = find_chore(name) is not None
            chore_report_cache[name] = "existing" if exists else "will be created"

        check_email(admin_email)

        planned = []
        for index, entry in enumerate(earned):
            target_email = name_map.get(entry.note, user_email)
            check_email(target_email)
            if create_chores:
                check_chore(entry.chore_name)
            wall_clock = entry.checked_at or datetime.combine(entry.date, time(default_hour, default_minute))
            timestamp = local_to_utc(wall_clock, tz)
            tag = tag_for(entry, index)
            already_imported = session.exec(select(Claim).where(Claim.original_note == tag)).first()
            planned.append((entry, target_email, timestamp, tag, already_imported))

        if args.reassign:
            reassign(session, planned, admin_email, find_user, args.commit)
            return

        to_create = [p for p in planned if p[4] is None]
        already_done = [p for p in planned if p[4] is not None]
        to_relink = [p for p in already_done if create_chores and p[4].kind == ClaimKind.adhoc]

        print(f"Parsed: {len(entries)} entries — {len(earned)} earned, "
              f"{len(skipped_expired)} expired (skipped), {len(skipped_incomplete)} incomplete (skipped)")
        if already_done:
            print(f"Already imported previously, skipping: {len(already_done)}")
        if to_relink:
            print(f"Already-imported ad-hoc claims that will be relinked to their chore: {len(to_relink)}")

        if create_chores:
            print(f"\nChores ({len(chore_report_cache)} distinct):")
            for name, label in sorted(chore_report_cache.items()):
                print(f"  {name:<20} {label} (value ${chore_values[name] / 100:.2f}, schedule=none, per_user)")

        print(f"\n{'Date':<12} {'Chore':<20} {'To':<32} {'Amount':>8}  {'Timestamp (' + args.timezone + ')'}")
        totals: dict[str, int] = {}
        for entry, target_email, timestamp, tag, _ in to_create:
            print(
                f"{entry.date.isoformat():<12} {entry.chore_name:<20} {report_cache[target_email]:<32} "
                f"${entry.value_cents / 100:>6.2f}  {timestamp.astimezone(tz).isoformat(timespec='minutes')}"
                + ("  (default time)" if entry.checked_at is None else "")
            )
            totals[target_email] = totals.get(target_email, 0) + entry.value_cents

        print("\nBalance impact:")
        for email, cents in totals.items():
            print(f"  {report_cache[email]}: +${cents / 100:.2f}")

        if not args.commit:
            print(f"\nDry run only — {len(to_create)} claim(s) NOT written. Pass --commit to apply.")
            return

        # Commit path: resolve for real now (get-or-create), all in one
        # transaction with the claims/transactions below.
        user_cache: dict[str, User] = {}
        chore_cache: dict[str, Chore] = {}
        chores_created = 0

        def get_or_create_user(email: str) -> User:
            if email not in user_cache:
                found = find_user(email)
                if found is None:
                    found = User(email=email, name="Unassigned (legacy import)")
                    session.add(found)
                    session.flush()
                    print(f"Created placeholder user {email!r} (id={found.id}) — reassign later, see script docstring.")
                user_cache[email] = found
            return user_cache[email]

        def get_or_create_chore(name: str, admin_id: int) -> Chore:
            nonlocal chores_created
            if name not in chore_cache:
                found = find_chore(name)
                if found is None:
                    chores_created += 1
                    found = Chore(
                        name=name,
                        value=chore_values[name],
                        schedule=ScheduleKind.none,
                        claim_mode=ClaimMode.per_user,
                        created_by=admin_id,
                    )
                    session.add(found)
                    session.flush()
                    print(f"Created chore {name!r} (id={found.id}, ${chore_values[name] / 100:.2f}) — "
                          f"review schedule/claim mode in Manage Chores.")
                chore_cache[name] = found
            return chore_cache[name]

        admin = get_or_create_user(admin_email)

        # Resolve/create every distinct chore up front, independent of
        # whether any particular claim still needs creating — see docstring.
        if create_chores:
            for name in chore_values:
                get_or_create_chore(name, admin.id)

        relinked = 0
        for entry, _target_email, _timestamp, _tag, existing in to_relink:
            chore = chore_cache[entry.chore_name]
            existing.chore_id = chore.id
            existing.kind = ClaimKind.chore
            existing.adhoc_name = None
            session.add(existing)
            relinked += 1

        for entry, target_email, timestamp, tag, _ in to_create:
            target = get_or_create_user(target_email)
            chore = chore_cache.get(entry.chore_name) if create_chores else None
            claim = Claim(
                kind=ClaimKind.chore if chore else ClaimKind.adhoc,
                chore_id=chore.id if chore else None,
                adhoc_name=None if chore else entry.chore_name,
                user_id=target.id,
                submitted_by=admin.id,
                submitted_at=timestamp,
                original_value=entry.value_cents,
                original_note=tag,
                status=ClaimStatus.approved,
                approved_value=entry.value_cents,
                resolved_by=admin.id,
                resolved_at=timestamp,
            )
            session.add(claim)
            session.flush()
            session.add(
                Transaction(
                    user_id=target.id,
                    claim_id=claim.id,
                    type=TransactionType.claim_payout,
                    amount=entry.value_cents,
                    created_by=admin.id,
                    created_at=timestamp,
                )
            )
        session.commit()
        print(f"\nCommitted {len(to_create)} claim(s) + transaction(s)"
              f"{f' and {chores_created} new chore(s)' if create_chores else ''}"
              f"{f'; relinked {relinked} previously-imported claim(s) to their chore' if relinked else ''}.")


if __name__ == "__main__":
    main()
