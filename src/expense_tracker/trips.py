"""Trip mode: one master expense row, plus a separate spreadsheet per trip.

The master Transactions tab stays the source of truth. A trip spreadsheet
is a copy of the rows whose Trip cell matches that trip.
"""

from __future__ import annotations

import calendar
import logging
import re
from dataclasses import dataclass
from datetime import date

from .ledger.base import TransactionRow
from .ledger.sheets.backend import FakeSheetsBackend, SheetsBackend
from .ledger.sheets.transactions import col_for, index_for

_log = logging.getLogger(__name__)

_TRIPS_TAB = "Trips"
_VACATION_TITLE = "Travelling/Vacations"
_REGISTRY = (
    "Trip ID", "Name", "Start", "End", "Budget", "Currency",
    "Status", "Spreadsheet ID", "URL", "Tab",
)
_TRIP_TXN = ("Date", "Category", "Note", "Vendor", "Amount", "Currency", "Amount USD", "Expense")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_PERSONAL = re.compile(r"\b(personal|not the trip|not a trip|no trip)\b", re.I)


@dataclass(frozen=True)
class Trip:
    trip_id: str
    name: str
    start: str
    end: str
    budget: float
    currency: str
    status: str
    spreadsheet_id: str
    url: str
    row_index: int
    tab: str = "Transactions"


class WorkbookFactory:
    """Creates and reopens trip spreadsheets. Tests use the in-memory one."""

    def create(self, title: str) -> tuple[SheetsBackend, str]:
        raise NotImplementedError

    def open(self, spreadsheet_id: str) -> SheetsBackend:
        raise NotImplementedError


class InMemoryWorkbookFactory(WorkbookFactory):
    def __init__(self) -> None:
        self._books: dict[str, FakeSheetsBackend] = {}

    def create(self, title: str) -> tuple[SheetsBackend, str]:
        spreadsheet_id = f"trip-{len(self._books) + 1}"
        book = FakeSheetsBackend(spreadsheet_id=spreadsheet_id, title=title)
        self._books[spreadsheet_id] = book
        return book, _url(spreadsheet_id)

    def open(self, spreadsheet_id: str) -> SheetsBackend:
        return self._books[spreadsheet_id]


class GspreadWorkbookFactory(WorkbookFactory):
    def __init__(self, client: object, master: object) -> None:
        self._client = client
        self._master = master

    def create(self, title: str) -> tuple[SheetsBackend, str]:
        from .ledger.sheets.gspread_backend import GspreadSheetsBackend

        try:
            sh = self._client.create(title)  # type: ignore[attr-defined]
        except Exception as exc:
            if "quota" not in str(exc).lower() and "storage" not in str(exc).lower():
                raise
            return self._add_vacation_tab(title)
        try:
            sh.sheet1.update_title("Overview")
        except Exception:
            _log.warning("could not rename the new trip sheet's first tab")
        _share_with_master_editors(sh, self._master)
        book = GspreadSheetsBackend(client=self._client, spreadsheet=sh)
        return book, _url(sh.id)

    def _add_vacation_tab(self, title: str) -> tuple[SheetsBackend, str]:
        from .ledger.sheets.gspread_backend import GspreadSheetsBackend

        try:
            sh = self._client.open(_VACATION_TITLE)  # type: ignore[attr-defined]
        except Exception as exc:
            raise ValueError(
                "I couldn't open Travelling/Vacations. Share that spreadsheet "
                "with the service account as Editor, then try again."
            ) from exc
        book = GspreadSheetsBackend(client=self._client, spreadsheet=sh)
        names = {ws.title.strip().lower() for ws in book.list_worksheets()}
        if title.strip().lower() in names:
            raise ValueError(f"Travelling/Vacations already has a tab named {title}.")
        book.create_worksheet(title, rows=500, cols=len(_TRIP_TXN))
        return book, _url(sh.id)

    def open(self, spreadsheet_id: str) -> SheetsBackend:
        from .ledger.sheets.gspread_backend import GspreadSheetsBackend

        sh = self._client.open_by_key(spreadsheet_id)  # type: ignore[attr-defined]
        return GspreadSheetsBackend(client=self._client, spreadsheet=sh)


def factory_for(master: SheetsBackend) -> WorkbookFactory:
    client = getattr(master, "client", None)
    spreadsheet = getattr(master, "spreadsheet", None)
    if client is None or spreadsheet is None:
        return InMemoryWorkbookFactory()
    return GspreadWorkbookFactory(client, spreadsheet)


class TripService:
    def __init__(self, master: SheetsBackend, books: WorkbookFactory | None = None) -> None:
        self._master = master
        self._books = books or factory_for(master)
        self._override: str | None = None
        self._registry: list[Trip] | None = None

    def handle(self, text: str) -> str | None:
        """Return a reply when ``text`` is a trip command, else None."""
        body = text.strip()
        lower = body.lower()
        if lower.startswith("/trip"):
            body = body.split(None, 1)[1] if " " in body else "help"
        elif (
            _DATE.search(body)
            and "trip" in lower
            and re.search(r"\b(create|start|make|add)\b", lower)
        ):
            body = "create " + body
        elif lower in {"end trip", "end the trip", "close trip", "close the trip"}:
            body = "close"
        elif lower in {"trip summary", "trip status"}:
            body = "summary"
        else:
            return None

        cmd, _, rest = body.strip().partition(" ")
        cmd = cmd.lower()
        try:
            if cmd in {"help", ""}:
                return _HELP
            if cmd == "list":
                return self._list()
            if cmd == "active":
                return self._describe(self._active())
            if cmd == "close":
                return self._close(rest.strip() or None)
            if cmd == "summary":
                return self._summary(rest.strip() or None)
            if cmd == "sync":
                return self._sync(rest.strip() or None)
            if cmd == "switch":
                return self._switch(rest.strip())
            if cmd == "create":
                return self._create(rest.strip())
        except ValueError as exc:
            return str(exc)
        return _HELP

    def set_override(self, force: str | None) -> None:
        """``daily`` or ``trip`` for the next expense only."""
        self._override = force

    def attach_name(self, user_text: str) -> str | None:
        """Trip name to stamp on a new expense, or None."""
        if self._override == "daily" or _PERSONAL.search(user_text):
            return None
        if self._override == "trip":
            chosen = self._active() or self._latest_open()
            return chosen.name if chosen else None
        active = self._active()
        return active.name if active else None

    def use_daily(self) -> str:
        """Stop tagging new expenses. The trip stays open."""
        active = self._active()
        if active is not None:
            self._set_status(active, "open")
        return "Mode: Daily"

    def resume(self, label: str) -> str:
        """Switch to a trip by name, and by year when two share a name."""
        target, message = self._match_label(label)
        if target is None:
            return message
        return self.use_trip(target.trip_id)

    def close_named(self, label: str) -> str:
        target, message = self._match_label(label)
        if target is None:
            return message
        self._set_status(target, "closed")
        return f"Closed {target.name} ({target.start[:4]}). It cannot be switched back on."

    def _match_label(self, label: str) -> tuple[Trip | None, str]:
        name, year = _split_label(label)
        if not name:
            return None, "Which trip?"
        matches = [
            trip for trip in self._load()
            if trip.name.lower() == name.lower()
            and (year is None or trip.start.startswith(year))
        ]
        if not matches:
            return None, f"No trip named {name}."
        if len(matches) > 1:
            years = ", ".join(sorted({trip.start[:4] for trip in matches}))
            return None, f"Which {name}? I have {years}. Say switch to {name} and the year."
        return matches[0], ""

    def stamp_copies(self, name: str, expenses: list[object]) -> None:
        """Copy spoken numbers onto the trip tab without changing other cells."""
        trip = self._by_name(name)
        if trip is None:
            return
        try:
            ws = self._trip_worksheet(trip)
        except Exception:
            return
        self._ensure_trip_header(ws)
        rows = ws.get_values("A2:H")
        used: set[int] = set()
        for offset, raw in enumerate(rows):
            cells = list(raw) + [""] * 8
            if str(cells[7]).strip():
                continue
            for expense in expenses:
                marker = id(expense)
                if marker in used:
                    continue
                when = getattr(expense, "when", None)
                amount = getattr(expense, "amount", None)
                if when is None or amount is None:
                    continue
                same_day = str(cells[0])[:10] == when.isoformat()
                same_kind = str(cells[1]).strip() == str(getattr(expense, "category", ""))
                try:
                    same_amount = abs(float(cells[4] or 0) - float(amount)) < 0.02
                except (TypeError, ValueError):
                    same_amount = False
                if same_day and same_kind and same_amount:
                    ws.update_values(f"H{offset + 2}", [[expense.expense_no]])
                    used.add(marker)
                    break

    def update_copy(
        self,
        name: str,
        expense_no: int,
        *,
        amount: float | None = None,
        category: str | None = None,
        when: str = "",
    ) -> None:
        trip = self._by_name(name)
        if trip is None:
            return
        try:
            ws = self._trip_worksheet(trip)
        except Exception:
            return
        for offset, raw in enumerate(ws.get_values("A2:H")):
            cells = list(raw) + [""] * 8
            numbered = str(cells[7]).strip() in {str(expense_no), f"{expense_no}.0"}
            same_row = when and str(cells[0])[:10] == when
            if not numbered and not same_row:
                continue
            row_no = offset + 2
            if amount is not None:
                ws.update_values(f"E{row_no}", [[amount]])
                ws.update_values(f"G{row_no}", [[amount]])
            if category is not None:
                ws.update_values(f"B{row_no}", [[category]])
            if not numbered:
                ws.update_values(f"H{row_no}", [[expense_no]])
            return

    def use_trip(self, trip_id: str) -> str:
        target = next((t for t in self._load() if t.trip_id == trip_id), None)
        if target is None:
            return "That trip is not on the list."
        if target.status == "closed":
            return f"{target.name} is closed."
        current = self._active()
        if current is not None and current.trip_id != target.trip_id:
            self._set_status(current, "open")
        self._set_status(target, "active")
        return f"Mode: {target.name}"

    def mode_line(self) -> str:
        active = self._active()
        return "Mode: Daily" if active is None else f"Mode: {active.name}"

    def mode_buttons(self) -> list[tuple[str, str]]:
        """(label, callback data) pairs for the Telegram keyboard."""
        buttons = [("Daily", "mode:daily")]
        open_trips = [t for t in self._load() if t.status != "closed"]
        buttons.extend((t.name, f"mode:{t.trip_id}") for t in open_trips)
        if open_trips:
            buttons.append(("Last → Daily", "mv:daily"))
            current = self._active() or open_trips[0]
            buttons.append((f"Last → {current.name}", f"mv:{current.trip_id}"))
        return buttons

    def move_last(self, trip_id: str | None) -> str:
        """Retag the latest daily-ledger row. None means daily-only."""
        found = self._last_master_row()
        if found is None:
            return "No expense to move."
        ws, row_index, raw = found
        previous = str(raw[index_for("trip")]).strip() if index_for("trip") < len(raw) else ""
        target = next((t for t in self._load() if t.trip_id == trip_id), None) if trip_id else None
        if trip_id and target is None:
            return "That trip is not on the list."
        name = target.name if target else ""
        ws.update_values(f"{col_for('trip')}{row_index}", [[name]])
        from dataclasses import replace
        row = replace(_row_from_cells(list(raw)), trip=name or None)
        if target is not None and previous.lower() != name.lower():
            self.project(row)
        elif not target and previous:
            old = self._by_name(previous)
            if old is not None:
                self._drop_trip_copy(old, row)
        where = name or "Daily"
        return f"Moved the last expense to {where}."

    def project(self, row: TransactionRow) -> str | None:
        """Copy one master row into its trip sheet. None means success."""
        if not row.trip:
            return None
        trip = self._by_name(row.trip)
        if trip is None:
            return f"Saved on the daily sheet. No trip sheet named {row.trip}."
        try:
            self._append_trip_row(trip, row)
        except Exception as exc:
            _log.warning("trip sheet update failed: %s", exc)
            return (
                "Saved on the daily sheet. The trip sheet did not update; "
                "send /trip sync."
            )
        return None

    # ─── commands ──────────────────────────────────────────────────────

    def _create(self, rest: str) -> str:
        name, start, end, budget, currency = _parse_create(rest)
        existing = next(
            (
                trip for trip in self._load()
                if trip.name.lower() == name.lower() and trip.start == start
            ),
            None,
        )
        if existing is not None:
            if existing.status == "closed":
                return f"{existing.name} is closed. Create it again with a different start date."
            switched = self._switch(existing.name)
            tab = f"\nTab: {existing.tab}" if existing.tab != "Transactions" else ""
            return switched + tab + "\nThis trip was already created."
        paused = self._active()
        if paused is not None:
            self._set_status(paused, "paused")
        trip_id = self._new_id(name, start)
        title = _trip_tab_title(name, start)
        book, url = self._books.create(title)
        tab = title if book.has_worksheet(title) else "Transactions"
        trip = Trip(
            trip_id=trip_id, name=name, start=start, end=end,
            budget=budget, currency=currency.upper(), status="active",
            spreadsheet_id=getattr(book, "spreadsheet_id", ""),
            url=url, row_index=0, tab=tab,
        )
        if tab == "Transactions":
            _build_trip_workbook(book, trip)
        else:
            book.get_worksheet(tab).update_values("A1:H1", [list(_TRIP_TXN)])
        self._append_registry(trip)
        lines = [
            f"Trip {name} is active ({start} to {end}).",
            f"Budget: {budget:,.2f} {currency.upper()}",
        ]
        if tab != "Transactions":
            lines.append(f"Tab: {tab}")
        lines.append(url)
        if paused is not None:
            lines.insert(1, f"{paused.name} is paused.")
        return "\n".join(lines)

    def _list(self) -> str:
        trips = self._load()
        if not trips:
            return "No trips yet. " + _CREATE_HINT
        return "\n".join(
            f"{t.status}: {t.name} ({t.start} to {t.end})" for t in trips
        )

    def _close(self, name: str | None) -> str:
        trip = self._by_name(name) if name else self._active()
        if trip is None:
            return "No active trip." if not name else f"No trip named {name}."
        self._set_status(trip, "closed")
        spent, count = self._spent(trip.name)
        return (
            f"Closed {trip.name}. {count} expense(s), "
            f"${spent:,.2f} of {trip.budget:,.2f} {trip.currency}."
        )

    def _summary(self, name: str | None) -> str:
        trip = self._by_name(name) if name else self._active()
        if trip is None:
            return "No active trip." if not name else f"No trip named {name}."
        spent, count = self._spent(trip.name)
        left = trip.budget - spent
        return (
            f"{trip.name} ({trip.status}): {count} expense(s), "
            f"${spent:,.2f} spent, ${left:,.2f} left of "
            f"{trip.budget:,.2f} {trip.currency}.\n{trip.url}"
        )

    def _switch(self, name: str) -> str:
        if not name:
            return "Usage: /trip switch Cali"
        target = self._by_name(name)
        if target is None:
            return f"No trip named {name}."
        if target.status == "closed":
            return f"{target.name} is closed. Create a new trip to keep logging."
        current = self._active()
        if current is not None and current.trip_id != target.trip_id:
            self._set_status(current, "paused")
        self._set_status(target, "active")
        return f"{target.name} is the active trip.\n{target.url}"

    def _sync(self, name: str | None) -> str:
        trip = self._by_name(name) if name else self._active()
        if trip is None:
            return "No active trip." if not name else f"No trip named {name}."
        copied = 0
        for row in self._master_rows(trip.name):
            if not self._already_copied(trip, row):
                self._append_trip_row(trip, row)
                copied += 1
        return f"Synced {copied} expense(s) to {trip.name}."

    def _describe(self, trip: Trip | None) -> str:
        if trip is None:
            return "No active trip. Everyday expenses stay on the daily sheet."
        return f"Active trip: {trip.name} ({trip.start} to {trip.end}).\n{trip.url}"

    # ─── registry + sheets ─────────────────────────────────────────────

    def _ensure_registry(self):
        header = [list(_REGISTRY)]
        if not self._master.has_worksheet(_TRIPS_TAB):
            ws = self._master.create_worksheet(_TRIPS_TAB, rows=100, cols=len(_REGISTRY))
            ws.update_values("A1:J1", header)
            return ws
        ws = self._master.get_worksheet(_TRIPS_TAB)
        found = ws.get_values("J1")
        if not found or str(found[0][0]).strip() != "Tab":
            ws.update_values("J1", [["Tab"]])
        return ws

    def _load(self) -> list[Trip]:
        if self._registry is None:
            self._registry = self._read_registry()
        return list(self._registry)

    def _read_registry(self) -> list[Trip]:
        if not self._master.has_worksheet(_TRIPS_TAB):
            return []
        values = self._ensure_registry().get_values("A2:J")
        trips: list[Trip] = []
        for offset, raw in enumerate(values):
            cells = list(raw) + [""] * (10 - len(raw))
            if not str(cells[0]).strip():
                continue
            trips.append(Trip(
                trip_id=str(cells[0]),
                name=str(cells[1]),
                start=str(cells[2]),
                end=str(cells[3]),
                budget=float(cells[4] or 0),
                currency=str(cells[5] or "USD"),
                status=str(cells[6] or "active"),
                spreadsheet_id=str(cells[7]),
                url=str(cells[8]),
                row_index=offset + 2,
                tab=str(cells[9] or "Transactions"),
            ))
        return trips

    def _active(self) -> Trip | None:
        return next((t for t in self._load() if t.status == "active"), None)

    def _latest_open(self) -> Trip | None:
        open_trips = [t for t in self._load() if t.status in {"open", "paused", "active"}]
        return open_trips[-1] if open_trips else None

    def _last_master_row(self):
        if not self._master.has_worksheet("Transactions"):
            return None
        ws = self._master.get_worksheet("Transactions")
        values = ws.get_values(f"A2:{col_for('trip')}")
        found = None
        for offset, raw in enumerate(values):
            if raw and str(raw[0]).strip():
                found = (ws, offset + 2, raw)
        return found

    def _drop_trip_copy(self, trip: Trip, row: TransactionRow) -> None:
        ws = self._trip_worksheet(trip)
        values = ws.get_values("A2:H")
        for offset, raw in enumerate(values):
            cells = list(raw) + [""] * 8
            same_number = (
                row.expense_no is not None
                and str(cells[7]).strip() in {str(row.expense_no), f"{row.expense_no}.0"}
            )
            same_row = str(cells[0])[:10] == row.date.isoformat() and str(cells[1]) == row.category
            if same_number or same_row:
                ws.delete_rows(offset + 2)
                return

    def _by_name(self, name: str | None) -> Trip | None:
        if not name:
            return None
        wanted = name.strip().lower()
        return next((t for t in self._load() if t.name.lower() == wanted), None)

    def _append_registry(self, trip: Trip) -> None:
        self._ensure_registry().append_rows([[
            trip.trip_id, trip.name, trip.start, trip.end, trip.budget,
            trip.currency, trip.status, trip.spreadsheet_id, trip.url, trip.tab,
        ]])
        self._registry = None

    def _set_status(self, trip: Trip, status: str) -> None:
        self._ensure_registry().update_values(f"G{trip.row_index}", [[status]])
        self._registry = None

    def _new_id(self, name: str, start: str) -> str:
        slug = re.sub(r"[^A-Z0-9]+", "-", name.upper()).strip("-") or "TRIP"
        base = f"{slug}-{start[:7]}"
        taken = {t.trip_id for t in self._load()}
        if base not in taken:
            return base
        n = 2
        while f"{base}-{n}" in taken:
            n += 1
        return f"{base}-{n}"

    def _master_rows(self, name: str) -> list[TransactionRow]:
        if not self._master.has_worksheet("Transactions"):
            return []
        ws = self._master.get_worksheet("Transactions")
        last = col_for("trip")
        values = ws.get_values(f"A2:{last}")
        trip_i = index_for("trip")
        out: list[TransactionRow] = []
        for raw in values:
            if trip_i >= len(raw) or str(raw[trip_i]).strip().lower() != name.lower():
                continue
            out.append(_row_from_cells(raw))
        return out

    def _trip_worksheet(self, trip: Trip):
        return self._books.open(trip.spreadsheet_id).get_worksheet(trip.tab or "Transactions")

    def _ensure_trip_header(self, ws) -> None:
        header = ws.get_values("A1:H1")
        actual = list(header[0]) if header else []
        if actual[:8] == list(_TRIP_TXN):
            return
        if not actual or actual[:7] == list(_TRIP_TXN[:7]):
            ws.update_values("A1:H1", [list(_TRIP_TXN)])

    def _append_trip_row(self, trip: Trip, row: TransactionRow) -> None:
        ws = self._trip_worksheet(trip)
        self._ensure_trip_header(ws)
        ws.append_rows([[
            row.date.isoformat(), row.category, row.note or "", row.vendor or "",
            row.amount, row.currency, row.amount_usd, row.expense_no or "",
        ]])

    def _already_copied(self, trip: Trip, row: TransactionRow) -> bool:
        for raw in self._trip_worksheet(trip).get_values("A2:G"):
            cells = list(raw) + [""] * 7
            if (
                str(cells[0]) == row.date.isoformat()
                and str(cells[1]) == row.category
                and float(cells[4] or 0) == float(row.amount)
            ):
                return True
        return False

    def _spent(self, name: str) -> tuple[float, int]:
        rows = self._master_rows(name)
        return sum(r.amount_usd for r in rows), len(rows)


def _build_trip_workbook(book: SheetsBackend, trip: Trip) -> None:
    tx = book.create_worksheet("Transactions", rows=500, cols=len(_TRIP_TXN))
    tx.update_values("A1:H1", [list(_TRIP_TXN)])
    if book.has_worksheet("Overview"):
        ov = book.get_worksheet("Overview")
    else:
        ov = book.create_worksheet("Overview", rows=20, cols=2)
    ov.update_values("A1:B7", [
        ["Trip", trip.name],
        ["Start", trip.start],
        ["End", trip.end],
        ["Budget", trip.budget],
        ["Spent", "=SUM(Transactions!G2:G)"],
        ["Remaining", "=B4-B5"],
        ["Status", "active"],
    ])


def _trip_tab_title(name: str, start: str) -> str:
    """Match the vacation workbook's tab names, such as ``California, October 2026``."""
    on = date.fromisoformat(start)
    return f"{name}, {calendar.month_name[on.month]} {on.year}"


def _parse_create(rest: str) -> tuple[str, str, str, float, str]:
    dates = _DATE.findall(rest)
    if len(dates) < 2:
        raise ValueError("Need a name and two dates: /trip create Cali 2026-11-01 2026-11-11 2500")
    start, end = dates[0], dates[1]
    if date.fromisoformat(end) < date.fromisoformat(start):
        raise ValueError("Trip end date is before the start date.")
    name = rest.split(start, 1)[0].strip()
    name = re.sub(
        r"^(?:create|start|make|add)\s+(?:a\s+|the\s+)?(?:new\s+)?",
        "",
        name,
        flags=re.I,
    )
    name = re.sub(r"^(?:a|the)\s+", "", name, flags=re.I)
    name = re.sub(r"\s+from$", "", name, flags=re.I)
    name = re.sub(r"\s+trip$", "", name, flags=re.I)
    name = re.sub(r"^(?:a )?trip(?: to| called)?\s+", "", name, flags=re.I).strip(" -")
    if not name:
        raise ValueError("Give the trip a name before the dates.")
    tail = rest.split(end, 1)[1]
    numbers = re.findall(r"\d+(?:\.\d+)?", tail)
    budget = float(numbers[0]) if numbers else 0.0
    currency_match = re.search(r"\b([A-Za-z]{3})\b", tail)
    currency = currency_match.group(1) if currency_match else "USD"
    return name, start, end, budget, currency


def _row_from_cells(raw: list) -> TransactionRow:
    def at(key: str) -> str:
        i = index_for(key)
        return str(raw[i]).strip() if i < len(raw) and raw[i] not in ("", None) else ""

    d = date.fromisoformat(at("date"))
    return TransactionRow(
        date=d,
        day=at("day"),
        month=at("month"),
        year=int(at("year") or d.year),
        category=at("category"),
        note=at("note") or None,
        vendor=at("vendor") or None,
        amount=float(at("amount") or 0),
        currency=at("currency") or "USD",
        amount_usd=float(at("amount_usd") or 0),
        fx_rate=float(at("fx_rate") or 1),
        source=at("source") or "chat",
        trip=at("trip") or None,
    )


def split_override(text: str) -> tuple[str, str | None]:
    """``d: rent`` forces daily; ``t: taxi`` forces the open trip."""
    match = re.match(r"^([dt])\s*:\s*(.+)$", text.strip(), re.I)
    if not match:
        return text.strip(), None
    force = "daily" if match.group(1).lower() == "d" else "trip"
    return match.group(2).strip(), force


def _split_label(label: str) -> tuple[str, str | None]:
    """'California 2026' -> ('California', '2026'). 'California' -> ('California', None)."""
    text = label.strip().strip(".,!")
    for word in ("trip", "the", "mode", "to"):
        if text.lower().startswith(word + " "):
            text = text.split(" ", 1)[1].strip()
    parts = text.split()
    if parts and parts[-1].isdigit() and len(parts[-1]) == 4:
        return " ".join(parts[:-1]), parts[-1]
    return text, None


def _url(spreadsheet_id: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/edit"


def _share_with_master_editors(new_sheet: object, master: object) -> None:
    try:
        perms = master.list_permissions()  # type: ignore[attr-defined]
    except Exception:
        return
    for perm in perms:
        email = perm.get("emailAddress") if isinstance(perm, dict) else None
        if not email or "iam.gserviceaccount.com" in email:
            continue
        try:
            new_sheet.share(email, perm_type="user", role="writer", notify=False)  # type: ignore[attr-defined]
        except Exception:
            _log.warning("could not share trip sheet with %s", email)


_CREATE_HINT = (
    "Create one with /trip create Cali 2026-11-01 2026-11-11 2500"
)
_HELP = (
    "Trip commands:\n"
    "  /trip create Cali 2026-11-01 2026-11-11 2500\n"
    "  /trip active\n"
    "  /trip summary\n"
    "  /trip list\n"
    "  /trip switch Cali\n"
    "  /trip close\n"
    "  /trip sync\n"
    "Buttons under each reply switch Daily and Trip.\n"
    "d: internet 70 logs one expense as daily. t: taxi 20 logs one as the trip."
)
