"""Подсчёт потери подтверждённых записей (RPO) по логу writer-пода.

Формат строк writer-скрипта:

    CONFIRMED <thread> <seq> <epoch>|<вставлено>|<адрес>|<старт postmaster>|<timeline>
    ERROR <thread> <seq> <epoch> <текст ошибки>

Поля после третьего необязательны: старый формат `CONFIRMED t s epoch`
по-прежнему разбирается, а новые строки несут идентичность сервера, по
которой восстанавливается окно двух primary (issue #63).

`seq` в каждой нити растёт только после успешного коммита, поэтому
подтверждённые последовательности — непрерывные префиксы. Это позволяет
считать потерю как разницу между максимальным подтверждённым и максимальным
фактически записанным `seq`, не путая её с дырами от неудачных попыток.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

CONFIRMED_RE = re.compile(
    r"^CONFIRMED\s+(\d+)\s+(\d+)\s+([0-9.]+)"
    r"(?:\|(-?\d+)\|([^|\s]*)\|([0-9.eE+-]*)\|([0-9A-Fa-f]*))?\s*$"
)
ERROR_RE = re.compile(r"^ERROR\s+(\d+)\s+(\d+)\s+([0-9.]+)\s*(.*)$")


@dataclass(frozen=True)
class WriteError:
    thread: int
    seq: int
    epoch: float
    message: str
    kind: str


# Каждая нить пишет seq с собственным смещением: thread * SEQ_BASE. Смещение
# нужно, чтобы значения seq были уникальны при отладке, но считать потери и
# подтверждённые строки надо по количеству, а не по абсолютному seq. Без
# вычитания смещения сумма confirmed_total получалась в миллиардах.
SEQ_BASE = 1_000_000_000


@dataclass(frozen=True)
class ThreadLoss:
    thread: int
    last_seq: int
    present_seq: int

    @property
    def confirmed(self) -> int:
        return max(0, self.last_seq - self.thread * SEQ_BASE + 1)

    @property
    def present(self) -> int:
        return max(0, self.present_seq - self.thread * SEQ_BASE + 1)

    @property
    def lost(self) -> int:
        return max(0, self.last_seq - self.present_seq)


@dataclass(frozen=True)
class LossReport:
    threads: tuple[ThreadLoss, ...]
    errors: tuple[WriteError, ...]
    present: dict[int, int]

    @property
    def confirmed_total(self) -> int:
        return sum(t.confirmed for t in self.threads)

    @property
    def present_total(self) -> int:
        return sum(t.present for t in self.threads)

    @property
    def lost_total(self) -> int:
        return sum(t.lost for t in self.threads)

    @property
    def loss_ratio(self) -> float:
        if self.confirmed_total == 0:
            return 0.0
        return self.lost_total / self.confirmed_total

    @property
    def errors_by_kind(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for error in self.errors:
            counts[error.kind] = counts.get(error.kind, 0) + 1
        return counts

    @property
    def in_doubt_total(self) -> int:
        """Записи, на которые клиент получил ошибку, но строка есть в таблице.

        Клиент не получил подтверждения (например, соединение оборвалось
        после коммита), но запись есть: это не потеря, а неопределённый
        исход. Считать её подтверждённой нельзя, иначе RPO занижается.

        Повтор той же строки, завершившийся успехом, даёт `seq` не больше
        максимального подтверждённого, поэтому в неопределённые попадают
        только ошибки выше подтверждённого префикса.
        """

        confirmed = {t.thread: t.last_seq for t in self.threads}
        rows = {
            (error.thread, error.seq)
            for error in self.errors
            if error.seq > confirmed.get(error.thread, -1)
        }
        return sum(
            1
            for thread, seq in rows
            if seq <= self.present.get(thread, 0)
        )

    def to_dict(self) -> dict:
        return {
            "threads": [
                {
                    "thread": t.thread,
                    "confirmed": t.confirmed,
                    "present": t.present,
                    "lost": t.lost,
                }
                for t in self.threads
            ],
            "confirmed_total": self.confirmed_total,
            "present_total": self.present_total,
            "lost_total": self.lost_total,
            "loss_ratio": round(self.loss_ratio, 6),
            "in_doubt_total": self.in_doubt_total,
            "errors": len(self.errors),
            "errors_by_kind": self.errors_by_kind,
        }


def classify_error(message: str) -> str:
    """Грубая классификация ошибок клиента во время отказа.

    Ключевые классы важны для отчёта: `read_only` означает, что клиент попал
    на бывший primary и получил отказ записи (fencing сработал), `connection` —
    что сервис ещё не переключился, `timeout` — что коммит ждал синхронную
    реплику дольше statement_timeout.
    """

    text = message.lower()
    if "read-only" in text or "cannot execute" in text and "recovery" in text:
        return "read_only"
    if "timeout" in text or "timed out" in text:
        return "timeout"
    if any(
        marker in text
        for marker in (
            "connection refused",
            "connection closed",
            "could not connect",
            "connection reset",
            "connection has been closed",
            "terminating connection",
            "server closed the connection",
            "no route to host",
            "operation not permitted",
            "could not translate host name",
        )
    ):
        return "connection"
    if "the database system is starting up" in text:
        return "starting"
    return "other"


@dataclass(frozen=True)
class ConfirmedEvent:
    thread: int
    seq: int
    epoch: float
    # Сколько строк вставил `INSERT ... RETURNING`: 0 — конфликт по
    # первичному ключу, то есть повтор уже записанной пары. Для окна двух
    # primary такая строка ничего не доказывает: её принял не старый сервер,
    # а она уже была. None — старый формат лога без поля.
    inserted: int | None = None
    server_addr: str | None = None
    postmaster_start: float | None = None
    timeline: str | None = None

    @property
    def identity(self) -> tuple[str, float | None, str]:
        return (
            self.server_addr or "",
            self.postmaster_start,
            self.timeline or "",
        )


def _float_or_none(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def parse_confirmed_events(lines: Iterable[str]) -> tuple[ConfirmedEvent, ...]:
    events: list[ConfirmedEvent] = []
    for raw in lines:
        match = CONFIRMED_RE.match(raw.strip())
        if match:
            events.append(
                ConfirmedEvent(
                    thread=int(match.group(1)),
                    seq=int(match.group(2)),
                    epoch=float(match.group(3)),
                    inserted=int(match.group(4)) if match.group(4) is not None else None,
                    server_addr=match.group(5) or None,
                    postmaster_start=_float_or_none(match.group(6)),
                    timeline=match.group(7) or None,
                )
            )
    return tuple(events)


def writer_identity_report(events: Iterable[ConfirmedEvent]) -> dict:
    """Окно двух primary по ledger'у подтверждённых записей (issue #63).

    Каждая подтверждённая строка несёт адрес сервера, время старта postmaster
    и timeline. Разные наборы этих полей — разные primary. `overlap_seconds`
    показывает, сколько времени старый primary продолжал подтверждать записи
    после первой записи на новом; `acked_on_old_after_promotion` — сколько
    таких записей. Проверка ролей в один момент этого не видит: к моменту
    проверки старый под уже может быть понижён, а клиент всё ещё получал от
    него `200 OK`.
    """

    materialized = [event for event in events if event.inserted != 0]
    groups: dict[tuple[str, float | None, str], dict] = {}
    for event in materialized:
        key = event.identity
        group = groups.setdefault(
            key,
            {
                "server_addr": key[0],
                "postmaster_start": key[1],
                "timeline": key[2],
                "first_epoch": event.epoch,
                "last_epoch": event.epoch,
                "confirmed": 0,
            },
        )
        group["first_epoch"] = min(group["first_epoch"], event.epoch)
        group["last_epoch"] = max(group["last_epoch"], event.epoch)
        group["confirmed"] += 1

    identities = sorted(groups.values(), key=lambda item: item["first_epoch"])
    ranks = {
        (identity["server_addr"], identity["postmaster_start"], identity["timeline"]): index
        for index, identity in enumerate(identities)
    }
    report: dict = {
        "identities": [
            {**identity, "first_epoch": round(identity["first_epoch"], 3),
             "last_epoch": round(identity["last_epoch"], 3)}
            for identity in identities
        ],
        "overlap_seconds": 0.0,
        "acked_on_old_after_promotion": 0,
    }
    if len(identities) < 2:
        return report

    # Перебираем записи, а не пары идентичностей: при серии отказов сервер
    # может быть повышен, понижен и повышен снова, поэтому «старый» — это
    # любой сервер, чей первый коммит был раньше записи, а «новый» — тот,
    # чей первый коммит успел пройти до неё. Так окно считается и для
    # второго, и для третьего отказов, а не только для первого.
    late: list[tuple[float, float]] = []
    for event in materialized:
        rank = ranks.get(event.identity)
        if rank is None or rank == len(identities) - 1:
            continue
        newer_starts = [
            identity["first_epoch"] for identity in identities[rank + 1:]
        ]
        if newer_starts and min(newer_starts) < event.epoch:
            late.append((event.epoch, min(newer_starts)))

    if late:
        report["acked_on_old_after_promotion"] = len(late)
        report["overlap_seconds"] = round(
            max(epoch - promoted for epoch, promoted in late), 3
        )
    return report


def parse_writer_log(lines: Iterable[str]) -> tuple[dict[int, int], tuple[WriteError, ...]]:
    """Возвращает максимальный подтверждённый seq по нитям и список ошибок."""

    confirmed: dict[int, int] = {}
    errors: list[WriteError] = []
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        match = CONFIRMED_RE.match(line)
        if match:
            thread = int(match.group(1))
            seq = int(match.group(2))
            confirmed[thread] = max(confirmed.get(thread, 0), seq)
            continue
        match = ERROR_RE.match(line)
        if match:
            thread = int(match.group(1))
            seq = int(match.group(2))
            epoch = float(match.group(3))
            message = match.group(4)
            errors.append(
                WriteError(
                    thread=thread,
                    seq=seq,
                    epoch=epoch,
                    message=message,
                    kind=classify_error(message),
                )
            )
    return confirmed, tuple(errors)


def compute_loss(
    confirmed: Mapping[int, int],
    present: Mapping[int, int],
    errors: Iterable[WriteError] = (),
) -> LossReport:
    """Сравнивает подтверждённые и фактически записанные последовательности.

    `present` — максимум `seq` в таблице после восстановления. Если нить не
    подтвердила ни одной записи, в отчёт она не попадает: потери там не может
    быть по определению.
    """

    threads = tuple(
        ThreadLoss(thread=thread, last_seq=seq, present_seq=present.get(thread, 0))
        for thread, seq in sorted(confirmed.items())
    )
    return LossReport(
        threads=threads,
        errors=tuple(errors),
        present=dict(present),
    )
