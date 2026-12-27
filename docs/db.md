# Database

`AsyncDB` keeps the objects of a dataclass as rows of a table, in an SQLite file.
Its methods are async. It is in `pip install esuls`, with no extra.

- [First example](#first-example)
- [Declaring a table](#declaring-a-table)
- [Reading](#reading)
- [Writing](#writing)
- [Transactions](#transactions)
- [Loops, threads, processes](#loops-threads-processes)
- [How long a call can wait](#how-long-a-call-can-wait)
- [What a cancellation, a crash or a power cut leaves](#what-a-cancellation-a-crash-or-a-power-cut-leaves)
- [Files, `close()` and checkpoints](#files-close-and-checkpoints)
- [When the dataclass changes](#when-the-dataclass-changes)
- [Parameters](#parameters)
- [Known limits](#known-limits)
- [Upgrading](#upgrading)

## First example

```python
import asyncio
from dataclasses import dataclass, field
from esuls import AsyncDB, BaseModel

@dataclass
class User(BaseModel):              # id, created_at, updated_at
    name: str = ""
    email: str = field(default="", metadata={"unique": True})
    age: int = field(default=0, metadata={"index": True})

async def main():
    async with AsyncDB("app.db", "users", User) as db:
        alice = User(name="Alice", email="alice@example.com", age=30)
        assert await db.save(alice)
        assert (await db.get_by_id(alice.id)).name == "Alice"

        await db.save_batch([User(name="Bob", email="bob@example.com", age=25),
                             User(name="Carol", email="carol@example.com", age=41)])
        adults = await db.find(age__gte=30, order_by="-age")
        assert [user.name for user in adults] == ["Carol", "Alice"]

        async with db.transaction() as conn:        # all of it, or nothing
            await db.update_fields(alice.id, age=31, conn=conn)
            await db.delete_many(name="Bob", conn=conn)
        assert await db.count() == 2

asyncio.run(main())
```

`AsyncDB(file, table, dataclass)` makes the folder of the file; the file and the
table are made by the first call that uses them. Make one object per table and
keep it for as long as the program runs: several on one file share its
connections. Close it at the end, with `async with` or `await db.close()`.

## Declaring a table

A `@dataclass` that inherits from one of these:

| Base | `id` | `created_at`, `updated_at` |
|---|---|---|
| `BaseModel`, the same as `TimestampedModel` | `str`, a new UUID | yes |
| `IdModel` | `str`, a new UUID | no |
| `TimestampedIntModel` | `int`, given by the file | yes |
| `IntIdModel` | `int`, given by the file | no |

They are in `esuls` and in `esuls.db_cli`. `created_at` is when the object was
made, and saving the row again does not change it. `updated_at` is set by every
write, except an `update_many` that gives it. `utcnow()` is the time they use. A
`datetime` with this name in a class of your own is set too; of another type, a `float`
say, it keeps what you give it.

Options of a field go in `field(metadata={...})`:

| Key | |
|---|---|
| `"unique": True` | No two rows with the same value, `None` apart. For a `Decimal` [the same digits](#known-limits) |
| `"index": True` | Faster filters and order on this field |
| `"foreign_key": "users.id"` | The value must be there, in that table of the same file. Make the `AsyncDB` of that table too, before the first use of this one: a table to create raises `NoReferencedTableError` without it, reads too |
| `"on_delete": "CASCADE"` | With `foreign_key`: deleting the other row deletes this one. Also `"SET NULL"`, `"SET DEFAULT"`, `"RESTRICT"`. Without it the other row cannot be deleted |
| `"primary_key": True` | Your own key, in a class without the bases above |
| `"required": False` | Takes None though there is no default, below |

A field is NOT NULL when it has no default and its type is neither `X | None` nor
another union, as `int | float`. The others take `None`.

For more than one field, in the class: `__unique_together__ = [("user_id", "day")]`
and `__table_constraints__ = ["CHECK (hours > 0)"]`.

```python
import asyncio
import enum
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from sqlalchemy.exc import IntegrityError
from esuls import AsyncDB, BaseModel, IntIdModel

class State(enum.Enum):
    OPEN = "open"
    PAID = "paid"

@dataclass
class User(BaseModel):
    email: str = field(default="", metadata={"unique": True})

@dataclass
class Work(IntIdModel):
    user_id: str | None = field(default=None, metadata={
        "index": True, "foreign_key": "users.id", "on_delete": "CASCADE"})
    day: date | None = None
    hours: Decimal = Decimal(1)
    state: State = State.OPEN
    tags: list[str] = field(default_factory=list)

    __unique_together__ = [("user_id", "day")]
    __table_constraints__ = ["CHECK (hours > 0)"]

async def main():
    users, work = AsyncDB("app.db", "users", User), AsyncDB("app.db", "work", Work)
    alice = User(email="alice@example.com")
    await users.save(alice)
    assert await work.save(Work(user_id=alice.id, day=date(2026, 1, 2), hours=Decimal("7.50"),
                                tags=["night"]))
    row = await work.find_one(user_id=alice.id)
    assert (row.id, row.hours, row.state, row.tags) == (1, Decimal("7.50"), State.OPEN, ["night"])

    for wrong in (Work(user_id="nobody"),                               # the foreign key
                  Work(user_id=alice.id, day=date(2026, 1, 2)),         # not unique
                  Work(hours=Decimal(0))):                              # the CHECK
        try:
            await work.save(wrong)
        except IntegrityError as error:
            print(error)
    assert await work.count() == 1                                      # none of the three

    await users.delete(alice.id)
    assert await work.count() == 0                                      # CASCADE
    await work.close()
    await users.close()

asyncio.run(main())
```

### Types

| Field | In the file | Filters and order | Comes back |
|---|---|---|---|
| `str` | TEXT | By character: `"Z"` before `"a"` | |
| `int`, `float`, `bool` | INTEGER, FLOAT, BOOLEAN | As numbers | A `float` NaN is stored as NULL, comes back as `None`; where the field is NOT NULL it is an `IntegrityError`. Infinity is kept |
| `int \| float` | NUMERIC | As numbers | `1.0` as the int `1` |
| `Decimal` | TEXT, every digit | As numbers: 9.5 equals 9.50. Sums are exact, up to 1000 digits | With the same digits |
| `datetime` | TEXT, in UTC | As instants, whatever the zone | In UTC. One without a zone is taken as UTC |
| `date` | DATE | | A `datetime` saved there loses its time |
| `time` | TEXT, with its offset | By what the clock shows, not as instants. Equal only with the same offset | |
| `UUID` | TEXT | As it is written | A `UUID` |
| `Enum` | Its value | As the value: ints as numbers, floats as text | The member |
| `bytes` | BLOB | | |
| `list`, `dict`, `tuple`, `set`, a dataclass, `Literal["a", "b"]`, other unions, `Any` | TEXT, as JSON | As the text of the JSON | As the annotation says: `list[Decimal]` as Decimals, a dataclass as itself. A tuple and a set as a list |

An alias, `NewType("Money", Decimal)` or `type Money = Decimal`, is stored as the
type it stands for; that of a `date` in a TEXT column. `X | None` as `X`.

The values are not checked against the annotation. Something else is saved if the column
can hold it, and what it cannot is an [error](#errors) when you save it:

| Field | Takes too | Refuses |
|---|---|---|
| `str` | An `int` and a `float`, which come back as text; a `date` and a `datetime` too, with a `DeprecationWarning` of Python; `bytes`, as they are | The rest, as a `Decimal` or a list, and an `int` beyond 64 bits |
| `int`, `int \| float` | Text, which comes back as the number it is, `"05"` as 5, or as text if it is none; a `float`; a `date`, a `datetime` and `bytes` as above | The same |
| `float` | An `int`, beyond 64 bits too, a `Decimal`, text or `bytes` that are a number | The rest |
| `Decimal` | An `int`, a `float`, text that is a number | The rest |
| `bool` | 1 and 0, 1.0 and 0.0 | The rest |
| `date` | A `datetime` | The rest, text too |
| `datetime`, `time` | | The rest: text, a `date` or a `datetime` for a `time`, a `date` or a `time` for a `datetime` |
| `bytes` | A `bytearray` | The rest, text too; a `memoryview` with a `TypeError`, as every field |
| `UUID`, `Enum` | Text that is a UUID; the value of a member | The rest, with a `ValueError` |
| Those kept as JSON | All that can be JSON, also of another type | The rest |

## Reading

| Method | Gives |
|---|---|
| `get_by_id(record_id)` | The row, or `None` |
| `find(order_by=None, limit=None, offset=None, **filters)` | A list of rows |
| `find_one(order_by=None, **filters)` | The first row, or `None` |
| `fetch_all()` | Every row |
| `find_columns(columns, *, order_by=None, limit=None, offset=None, **filters)` | A list of dicts with these columns |
| `stream(order_by=None, batch_size=1000, **filters)` | The rows one at a time, in `async for` |
| `count(**filters)` | How many |
| `exists(**filters)` | Whether there is one |
| `aggregate(*, group_by=None, count=False, count_distinct=None, sum=None, avg=None, min=None, max=None, having=None, order_by=None, limit=None, **filters)` | A list of dicts, [below](#sums-and-groups) |

A row is a new object of the dataclass: changing it changes nothing in the file
until you save it.

### Filters

`column=value`, or `column__operator=value`. With more than one, all have to be
true.

| Operator | |
|---|---|
| `eq`, or none | Equal. `None` finds the rows without a value |
| `neq` | Different. A row without a value is not found, but `neq=None` finds those that have one |
| `gt`, `gte`, `lt`, `lte` | |
| `between=(low, high)` | Both included |
| `in`, `not_in` | Any number of values, in anything but a `str` or `bytes`; of `bytes` no more than 32766. `None` among them matches no row, and makes `not_in` find nothing at all |
| `like` | `%` is any text, `_` any character. A to Z in capitals or not are the same, other letters are not |
| `is_null`, `not_null` | `True` or `False` |

`like` reads the text that is in the file; of a text kept as JSON, in a `Literal`, a union or an
`Any`, what is between its quotes. With a `datetime`, `time`, `Decimal` or `bytes` field it raises
`StatementError`: for a month write
`at__gte=datetime(2026, 12, 1), at__lt=datetime(2027, 1, 1)`.

A name or an operator that is not there raises `ValueError`. A column called like a
parameter, `limit` say, takes `limit__eq=`. To compare with another column use
`db.col("name")`. For an `OR`, or anything else, there is
[SQL](#sql-of-your-own).

`order_by` is `"name"`, `"-name"` for the greatest first, or a list of them. Rows
without a value come first, and last with `-`. Without `order_by` the order is
whatever SQLite finds first.

```python
import asyncio
from dataclasses import dataclass
from esuls import AsyncDB, IdModel

@dataclass
class Task(IdModel):
    name: str = ""
    spent: int = 0
    budget: int = 10
    owner: str | None = None

async def main():
    async with AsyncDB("app.db", "tasks", Task) as db:
        await db.save_batch([Task("1", "Paint", 12), Task("2", "print", 3, owner="Bob"),
                             Task("3", "Sand", 7, owner="Alice")])

        async def names(**query):
            return [task.name for task in await db.find(**query)]

        assert await names(name__like="p%", order_by="name") == ["Paint", "print"]
        assert await names(spent__between=(3, 7), order_by="-spent") == ["Sand", "print"]
        assert await names(spent__gt=db.col("budget")) == ["Paint"]
        assert await names(owner=None) == ["Paint"]
        assert await names(owner__neq="Bob") == ["Sand"]                # not Paint
        assert await names(order_by=["owner", "name"], limit=2) == ["Paint", "Sand"]
        assert await names(id__in=["1", "2", "9"], order_by="id") == ["Paint", "print"]
        assert await db.find_columns(["id", "spent"], name="Sand") == [{"id": "3", "spent": 7}]
        assert await db.exists(owner="Alice") and await db.find_one(owner="Zoe") is None

asyncio.run(main())
```

### Sums and groups

`aggregate` takes `count=True`, and one column or a list of them for
`count_distinct`, `sum`, `avg`, `min`, `max`. The keys of the result are the columns
of `group_by`, `count`, and `sum_<column>` and so on. `having` filters the groups, with
the operators of the filters on those keys; `order_by` takes the keys too. It wants
at least one aggregate, and gives no group when no row matches. Without `group_by` it
gives one dict, with `None` for the sum of nothing, or none if `having` or `limit=0` leaves
it out.

```python
import asyncio
from dataclasses import dataclass
from decimal import Decimal
from esuls import AsyncDB, IdModel

@dataclass
class Sale(IdModel):
    city: str = ""
    amount: Decimal = Decimal(0)

async def main():
    async with AsyncDB("app.db", "sales", Sale) as db:
        await db.save_batch([Sale(city="Rome", amount=Decimal("0.10")),
                             Sale(city="Rome", amount=Decimal("0.20")),
                             Sale(city="Oslo", amount=Decimal(5))])
        groups = await db.aggregate(group_by="city", count=True, sum="amount",
                                    having={"count__gte": 2}, order_by="-sum_amount")
        assert groups == [{"city": "Rome", "count": 2, "sum_amount": Decimal("0.30")}]
        assert await db.aggregate(sum="amount", city="Paris") == [{"sum_amount": None}]

asyncio.run(main())
```

### Many rows

`stream()` reads `batch_size` rows at a time, for a table too large for the memory.
It gives the rows of when it began, whatever is written meanwhile. If you leave its
loop before the end, close it, or it keeps the file open:

```python
import asyncio
from contextlib import aclosing
from dataclasses import dataclass
from esuls import AsyncDB, IntIdModel

@dataclass
class Event(IntIdModel):
    size: int = 0

async def main():
    async with AsyncDB("app.db", "events", Event) as db:
        await db.save_batch(Event(size=n) for n in range(5000))
        total = 0
        async for event in db.stream(order_by="id"):
            total += event.size
        assert total == sum(range(5000))

        async with aclosing(db.stream(batch_size=100, size__gte=1000)) as events:
            async for event in events:
                if event.size == 1500:
                    break

asyncio.run(main())
```

### SQL of your own

`transaction(read_only=True)` gives a connection that reads: each `conn.execute()` of the
block sees the file as the first that read it found it, and a write raises `OperationalError`.
`conn.commit()`, `conn.rollback()` and a `COMMIT`, an `END` or a `ROLLBACK` in SQL raise
`sqlalchemy.exc.InvalidRequestError`, and the block goes on with the file it was reading. Other ways
to end it are not refused: the end of a `with conn.begin():` of yours, a
`conn.run_sync(lambda c: c.commit())`, a `commit()` or an `executescript()` of the connection of
`sqlite3` under it. After one of those the next `conn.execute()` raises that error. But if you also
begin a transaction there, as with `executescript("BEGIN")`, nothing notices, and the block reads a
newer file. To read one open another block. `conn.begin_nested()` can be used. `find` and the other
methods do not use the connection: they see what was written since.
`await conn.execute(...)` takes `text("...")` with `:name` parameters, or the
statements of SQLAlchemy, and gives an SQLAlchemy result. The values are those in
the file: a `Decimal` or a `datetime` is text.

```python
import asyncio
from dataclasses import dataclass
from sqlalchemy import text
from esuls import AsyncDB, IdModel

@dataclass
class Task(IdModel):
    name: str = ""
    spent: int = 0

async def main():
    async with AsyncDB("app.db", "tasks", Task) as db:
        await db.save_batch([Task("1", "Paint", 12), Task("2", "Print", 3), Task("3", "Sand", 7)])
        async with db.transaction(read_only=True) as conn:
            result = await conn.execute(
                text("SELECT name FROM tasks WHERE spent > :most OR name = :name ORDER BY name"),
                {"most": 10, "name": "Sand"})
            assert [row.name for row in result] == ["Paint", "Sand"]

asyncio.run(main())
```

### What holds the event loop

A short read runs on the event loop, which does nothing else meanwhile; what may read
many rows runs in a thread, and so do `aggregate` and `stream`. The library decides from the
call, not from the data; for the writes of one row from the disk too, below. On the loop:

- one filter, equal or `in` with a list, tuple or set of up to 1000 values, on `id` or on a
  unique column, but not `=None`, which many rows may have. Other filters may go with it;
- `find`, `find_one`, `find_columns` with one such filter on another indexed column, or
  `=None` on a unique one, no `order_by`, and `limit` plus `offset` up to 1000; `count` and
  `exists` with that filter only;
- no filter, `limit` plus `offset` up to 1000, and at most one `order_by` column,
  indexed; `exists()`;
- `save`, `update_fields`, `delete`, and `update_many` or `delete_many` on such an `id`
  or unique column. Not a `delete` that takes many rows with it, by `CASCADE`, nor one on a
  table with a foreign key to it that has no index. With `synchronous="FULL"` they do so only
  in a `transaction()`;
- in a `transaction()`, `save_batch` of up to 1000 objects and `save_each` of up to 10, and any
  read of a table whose first use is in the block;
- **`await conn.execute(...)`, whatever it reads.** For a long one use `find`,
  `stream` or `update_many`;
- the import of SQLAlchemy, about 0.4 s, the first time that the program uses a name of the database:
  in a coroutine, if it writes `esuls.AsyncDB` there after an `import esuls`. Write
  `from esuls import AsyncDB` at the top.

While the disk is slow, `save`, `update_fields`, `delete`, and `update_many` or `delete_many` of one row
run in a thread, and so does the end of a `transaction()`, not the writes in it: when a background
fsync, or the opening of a file, new or not, or the making of a table, has lasted more than 50 ms, and
until 10 s after that or after a COMMIT of more than 10 ms. The `save`s, `delete`s and `update_fields` without an expression that
a COMMIT saves count in its time, if they are not in a block; and the first background fsync, or one that
follows a slow one, is taken for slow as long as it lasts.

An index on a `Decimal`, `unique` or not, does not count: those filters read the table. A loop of short
calls, `for x in items: await db.save(x)`, lets the other tasks run every 10 ms or so, also in a
`transaction()` and when all of them fail. One of `await conn.execute(...)` never does: put an `await asyncio.sleep(0)` in it.

## Writing

| Method | Gives | An error of the database |
|---|---|---|
| `save(item, skip_errors=False, *, on_conflict=None, max_retries=3, conn=None)` | `True`, saved | Raises. With `skip_errors=True` it gives `False`, and a warning in the log |
| `save_batch(items, *, on_conflict=None, max_retries=3, conn=None, **deprecated_kwargs)` | How many | Raises, and saves none |
| `save_each(items, *, on_conflict=None, max_retries=3, conn=None)` | How many it saved | Skips that item, with a warning, and saves the others. What is not of one item, a locked file or a full disk, raises |
| `update_fields(record_id, /, *, max_retries=…, conn=…, **values)` | Whether the row is there | Raises |
| `update_many(values, /, *, max_retries=…, conn=…, **filters)` | How many rows matched | Raises, and changes none |
| `delete(record_id, *, max_retries=3, conn=None)` | Whether the row was there | Raises |
| `delete_many(*, max_retries=…, conn=…, **filters)` | How many | Raises, and deletes none |

When one returns, it is in the file, and other processes see it; with `conn=`, when the
block ends.

**`save` writes the whole object.** If the row is there it replaces every column but
`created_at`, also with the defaults of the fields you did not give. To change some,
`update_fields`. The row it replaces is the one with the same `id`, or with
`on_conflict="email"` the one with that email, which keeps its `id`. It takes a field
with `"unique": True`, or a tuple of them: one of `__unique_together__`, or a primary key of
two columns. A UNIQUE written in `__table_constraints__` raises `ValueError`. The object you
pass is not changed: with an `int` id given by the file it stays `None`.

With a primary key of two columns there is no default: `save`, `save_batch` and `save_each`
without `on_conflict` raise `ValueError`, and so do `get_by_id`, `update_fields` and `delete`.
Use `find_one`, `update_many` and `delete_many`.

`update_fields` and `update_many` take `db.col("n") + 1` as a value: read and written
in one step, so that no update is lost. `update_many` and `delete_many` want at least
one filter: for all the rows write `id__neq=None`. With nothing to write nothing is looked
at: `update_fields(id)` gives `False`, `update_many({}, …)` and `save_batch([])` 0.

```python
import asyncio
from dataclasses import dataclass, field
from sqlalchemy.exc import IntegrityError
from esuls import AsyncDB, BaseModel

@dataclass
class User(BaseModel):
    email: str = field(default="", metadata={"unique": True})
    name: str = ""
    visits: int = 0

async def main():
    async with AsyncDB("app.db", "users", User) as db:
        first = User(email="alice@example.com", name="Alice", visits=3)
        await db.save(first)

        # Same email, another id
        again = User(email="alice@example.com", name="Alice B.")
        try:
            await db.save(again)
        except IntegrityError as error:
            assert "UNIQUE constraint failed: users.email" in str(error)
        assert await db.save(again, skip_errors=True) is False
        assert await db.save(again, on_conflict="email")
        row = await db.find_one(email="alice@example.com")
        assert (row.id, row.name, row.visits) == (first.id, "Alice B.", 0)

        assert await db.update_fields(first.id, visits=db.col("visits") + 1)
        assert not await db.update_fields("nobody", visits=1)
        assert await db.update_many({"name": "?"}, visits__lt=10) == 1

        good, bad = User(email="bob@example.com"), User(email="alice@example.com")
        try:
            await db.save_batch([good, bad])
        except IntegrityError:
            assert await db.count() == 1            # none of the two
        assert await db.save_each([good, bad]) == 1
        assert await db.delete_many(id__neq=None) == 2

asyncio.run(main())
```

### Errors

They are those of `sqlalchemy.exc`:

| Exception | Why |
|---|---|
| `IntegrityError` | A UNIQUE, a foreign key, a CHECK, a NOT NULL |
| `OperationalError` | `database is locked`: the wait [was too long](#how-long-a-call-can-wait). A full disk. SQL that is wrong |
| `StatementError` | A value that its column [cannot store](#types). The two above are ones too, and the `ProgrammingError` of a `Decimal` or a list in a `str` or an `int` field. An `int` beyond 64 bits in those fields is the `OverflowError` of Python in `save_batch` and `update_many`, and in a filter on them |

An object of another class is a `TypeError` in `save` and `save_batch`; `save_each` skips it.

`save(item, skip_errors=True)` gives `False` for all of these, with a warning in the log. It still
raises for:

- a mistake in the call: a name that is not there, an `on_conflict` that is not unique,
  a value that the `Enum` or the `UUID` does not take (`ValueError`), a `memoryview` (`TypeError`);
- a `save` without `conn=` inside a [block](#transactions) on the same file (`RuntimeError`);
- a table that cannot be prepared at its first use: a migration that fails,
  `strict_schema`, a file locked for too long, a [foreign key](#declaring-a-table) to a table without
  its `AsyncDB`. With `conn=` that foreign key gives `False`, as any other error of the database there.

## Transactions

`async with db.transaction() as conn:` makes the writes of the block one: at the end
all of them are in the file, and if an exception leaves the block, none. Pass
`conn=conn` to each write, also to those of other `AsyncDB` on the same file.

```python
import asyncio
from dataclasses import dataclass
from sqlalchemy import text
from esuls import AsyncDB, IdModel

@dataclass
class Account(IdModel):
    balance: int = 0
    __table_constraints__ = ["CHECK (balance >= 0)"]

@dataclass
class Move(IdModel):
    account: str = ""
    amount: int = 0

async def main():
    accounts, moves = AsyncDB("app.db", "accounts", Account), AsyncDB("app.db", "moves", Move)
    await accounts.save_batch([Account("a", 100), Account("b", 0)])

    async def pay(amount):
        async with accounts.transaction() as conn:
            for id, change in (("b", amount), ("a", -amount)):
                await accounts.update_fields(id, balance=accounts.col("balance") + change, conn=conn)
                await moves.save(Move(account=id, amount=change), conn=conn)
            row = await conn.execute(text("SELECT balance FROM accounts WHERE id = 'a'"))
            return row.scalar_one()

    assert await pay(30) == 70
    try:
        await pay(500)                                  # the CHECK: nothing of it is left
    except Exception as error:
        assert "CHECK constraint failed" in str(error)
    assert (await accounts.get_by_id("b")).balance == 30
    assert await moves.count() == 2
    await accounts.close()
    await moves.close()

asyncio.run(main())
```

**In a block let one task write**, the one that opened it, a write after the other. The slow work, as
network, files or computing, goes before the block, with `gather` or `create_task` if you want; in
the block, a `save_batch` or a loop saves what it gave.

- The block has one connection, that does one write at a time: more tasks save no time.
- They write in the order in which each comes to it, which need not be that of the `gather`; and one
  that nobody awaits may be still running when the block ends.
- While the block waits for the network, the other writes of the file wait for the block.

What you read before the block may have changed by the time you write: for a new value made from the
old one use `update_fields(id, n=db.col("n") + 1, conn=conn)`, or read it again in the block with
`conn.execute()`.

```python
import asyncio
from dataclasses import dataclass
from esuls import AsyncDB, IdModel

@dataclass
class Page(IdModel):
    size: int = 0

@dataclass
class Visit(IdModel):
    pages: int = 0

async def download(address):
    await asyncio.sleep(0.1)                            # the network
    return Page(address, size=len(address))

async def main():
    pages, visits = AsyncDB("app.db", "pages", Page), AsyncDB("app.db", "visits", Visit)
    found = await asyncio.gather(*[download(address) for address in ("/", "/news", "/about")])

    async with pages.transaction() as conn:             # only now, and only to write
        await pages.save_batch(found, conn=conn)
        await visits.save(Visit(pages=len(found)), conn=conn)

    assert await pages.count() == 3
    await pages.close()
    await visits.close()

asyncio.run(main())
```

In the block:

- An exception of a write that you catch inside the block leaves the others in place;
  `save_batch` undoes itself only. `save` with `skip_errors=True` gives `False` in place of the
  exception, and the block goes on without that row. But a full disk undoes the
  whole block, and what follows raises (`save` with `skip_errors=True` gives `False`), its end too.
- `find` and the other reads do not see what the block has written: they take no `conn=`.
  `conn.execute()` sees it. Of a table whose first use is in the block they do see it.
- A write without `conn=`, another `transaction()` on the same file, or `close()` of its
  last `AsyncDB`, raises `RuntimeError` at once: it would wait for the block for ever. Also
  in a task that the block started. `transaction(read_only=True)` can be opened there, and
  reads the file without the block's writes.
- If tasks write in it all the same, await them inside the block. Its end waits for the statement
  that one of them is running, which is saved or undone with the block, though the call gives its
  result. What they call later raises `ResourceClosedError`, or gives `False` if it is a `save` with
  `skip_errors=True`; and so may what waits behind that statement.
- `conn.commit()` and `conn.rollback()`, without `await`, end the transaction early. After it a
  write or a `conn.execute()` raises, and `save(skip_errors=True)` gives `False`. `COMMIT`, `END`
  or `ROLLBACK` in SQL raises `InvalidRequestError`, and ends nothing.
- `conn.begin_nested()` is a savepoint: `rollback()` on it undoes what was written since,
  by any task.
- The rows of `conn.execute()` are read at once, so that what the block does next does not
  change them, and can be used after the block. `execution_options={"yield_per": 1000}` reads
  them little by little with a `select()` of SQLAlchemy, not with `text()`.
- `save` on an `int` id: `SELECT last_insert_rowid()` right after it gives the new id. Not if it
  replaced a row: then it is 0, or the id of an insert before it, of another table too.

While the block is open the other writes of the file wait for its end, those of this
program and of others; reads do not wait, but for the first use of a table, and see the file
without it.

Two files are two transactions: one can be saved and the other not.

## Loops, threads, processes

- **Tasks** of an event loop write one at a time, in the order in which they call: the last call wins,
  be it a `save`, a `save_batch`, an `update_many` or a `delete`, and what refers to a row of another
  table comes after it. `gather` and `create_task` call in the order in which you write them; a
  `transaction()` has its place from its `async with`. The `save`s, `delete`s and `update_fields` without an
  expression that wait next to each other, with no other write called in between, are written
  together, up to 256; one that breaks a constraint fails alone. Not if only the COMMIT finds it, as with a
  foreign key that you make `DEFERRED` with SQLAlchemy: they all raise its error, and none is saved.
  There is no order:
  - among the writes called while a table is made ready, at its first use, also during or after `close()`
    or after a migration: those on that table too, and between them and the others. Of a `gather` of
    `save`s of one row the last may not win. If it matters, `await db.count()` before them;
  - between two event loops, or two programs;
  - between the tasks of one `transaction()`, but [that in which they come to it](#transactions).
- **Reads** wait for nobody and go on together, but for the first use of a table.
- **Event loops**: the same `AsyncDB` works in several `asyncio.run()`, one after the
  other or at once in several threads. Each loop that writes has a connection of its own, and
  its open files, until it ends: with a hundred loops mind `ulimit -n`.
  A loop closed in the middle of a transaction leaves the file locked until the
  process uses esuls from another loop: end your loops with `asyncio.run()`.
- **Processes**: several can write to a file, and queue for it.
- **Fork**: `close()` every `AsyncDB` before a fork (`multiprocessing` with `"fork"`, gunicorn
  `--preload`), or start the processes with `"spawn"`. In a child, a file that the parent had open
  raises `RuntimeError`. A read given up halfway keeps it open after `close()`, until it ends. If
  another thread was using SQLite at the fork, any file may raise it, the first time after 30 s.

```python
import asyncio
import threading
from dataclasses import dataclass
from esuls import AsyncDB, IntIdModel

@dataclass
class Hit(IntIdModel):
    page: str = ""

hits = AsyncDB("app.db", "hits", Hit)

async def record(page):
    await asyncio.gather(*[hits.save(Hit(page=page)) for _ in range(100)])

threads = [threading.Thread(target=lambda page=page: asyncio.run(record(page))) for page in "abc"]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join()
assert asyncio.run(hits.count()) == 300
asyncio.run(hits.close())
```

## How long a call can wait

| Who waits | For what | How long |
|---|---|---|
| A read | | It does not |
| `save`, `delete`, and `update_fields` without an expression as `db.col("n") + 1` | The writes before it, of anyone | 30 s |
| The other writes, `transaction()` | Those of the same event loop | No limit. 30 s from inside a `transaction()` on another file |
| | Another event loop, process or program | 30 s |
| The first use of a table, reads too, also after `close()` | The writes of the same event loop, a `transaction()` too | No limit |
| | Another event loop, process or program that writes | 30 s |
| `checkpoint()` | The writes, as `save_batch` does | As above |
| `checkpoint()` in another mode than `"PASSIVE"` | The writes of the same event loop | No limit |
| | The reads, and another event loop, process or program that writes | 10 s, then `busy` is 1. An `asyncio.timeout()` comes only after them |
| `close()` | The writes of the same event loop, a `transaction()` too | No limit |
| | Those in progress of the other event loops | 30 s, then a warning: the file is still open |

After the 30 s it is `OperationalError`, `database is locked`, and nothing has been written. Only if
your code has held the event loop past them, and the file is free when it lets it go, the writes that
are not a `save`, a `delete` or an `update_fields` without an expression go on, late.
`save` with `skip_errors=True` gives `False`, but at the first use of its table it raises too. The
event loop is free meanwhile. For a shorter limit use `asyncio.timeout()`.

## What a cancellation, a crash or a power cut leaves

A write, a batch or a `transaction()` is in the file whole, or not at all.

| What happens | What is in the file |
|---|---|
| A cancellation or `asyncio.timeout()` while the call waits for its turn | Nothing of it |
| The same inside a `transaction()` | Nothing of the block, but what a `conn.commit()` had saved |
| The same while a write, or the end of a block, is being saved | **Perhaps all of it**, though the call raised `CancelledError` or `TimeoutError` |
| The same just after: a write that ends lets the other tasks run, every 10 ms or so, and it may come then | **All of it**, though the call raised the same. Nothing if the write had failed: its error, or the `False` of `skip_errors=True`, is not told. With `conn=` the call tells how it went, and the cancellation [comes later](#known-limits) |
| Ctrl-C under `asyncio.run()` | It cancels the task: as above |
| The process dies, also `kill -9` | Every write that had returned |
| A power cut, with `synchronous="NORMAL"`, the default | The last writes may be gone, though they had returned |
| A power cut, with `synchronous="FULL"` | Every write that had returned |

After a write that was cancelled only the file tells: look, or make the write one that can be
repeated, with an `id` or an `on_conflict` of your own.

With `"NORMAL"` a power cut undoes what was written after the last fsync, and nothing before
it: the file is good, as it was some moments before. esuls does one in the background each
time the log of writes has grown by 1000 pages (4 MB). With `"FULL"` each write returns after
an fsync, and writes that wait together share one. What `conn.commit()` saves in a block has
its fsync when the block ends, also by an exception or a cancellation, which go on after it.

`synchronous` belongs to the file: give the same to all its `AsyncDB`, or to the first and
leave it out in the others. Two different values raise `ValueError`.

If an fsync fails, with `"FULL"` the writes that waited for it raise, and so do all the later ones
until the file is closed and opened again; `save` with `skip_errors=True` gives `False`. They may be
in the file. A block that ends with an exception after a `conn.commit()` raises that exception: a
note of it, in its `__notes__`, says that the fsync has failed, and so does an error in the log.

## Files, `close()` and checkpoints

SQLite writes in a log beside the file: while it is open there are `app.db`, `app.db-wal`
and `app.db-shm`. **What was written last is in the `-wal`**: never delete it. Copy the file with
the `backup()` of `sqlite3`; or copy `app.db` after `close()`, when no `app.db-wal` is left. It is
there as long as something has the file open: a `stream()`, a `transaction(read_only=True)`, another
`AsyncDB`, another program. A copy without it may lack the last writes, or the tables; one of the
three while they are in use may be broken.

`close()` waits for the writes in progress, puts the log into the file and closes it: only
`app.db` is left, if no read is open and no other program has the file. It is the last
`AsyncDB` of a file that does it. Closing twice is fine, and an `AsyncDB` used again opens the
file again. Without `close()` nothing is lost, but the files stay open until the program ends,
with a `ResourceWarning` if Python shows them.

A checkpoint puts the log into the file so that it does not grow. One runs by itself, in a
thread, each time the log reaches 4000 pages (16 MB); a read left open, as a `stream()`
abandoned halfway, keeps the log growing. `checkpoint(mode="PASSIVE")` runs one now and gives
`(busy, pages in the log, pages put into the file)`. `"FULL"`, `"RESTART"` and `"TRUNCATE"` wait
for the reads too, and `"TRUNCATE"` empties the log.

```python
import asyncio
import os
import sqlite3
from dataclasses import dataclass
from esuls import AsyncDB, IdModel

@dataclass
class Note(IdModel):
    text: str = ""

async def main():
    db = AsyncDB("app.db", "notes", Note, synchronous="FULL")
    await db.save(Note(text="on the disk when save() returns"))
    assert sorted(os.listdir()) == ["app.db", "app.db-shm", "app.db-wal"]

    source, copy = sqlite3.connect("app.db"), sqlite3.connect("copy.db")
    source.backup(copy)
    source.close()
    copy.close()

    assert await db.checkpoint("TRUNCATE") == (0, 0, 0)
    assert os.path.getsize("app.db-wal") == 0
    await db.close()
    assert sorted(os.listdir()) == ["app.db", "copy.db"]

asyncio.run(main())
```

## When the dataclass changes

The first use of a table compares it with the dataclass. What can be done without
rebuilding the table is done; most of the rest is a warning in the log, and everything goes on.

| In the dataclass | In the table |
|---|---|
| A new field | The column is added. The rows there get the default when it is a value, or a `default_factory` that is `list`, `dict`, `set`, `frozenset` or `tuple`; `None` when it is another function or a `float` infinity, there is none, or the field is `unique`. A `foreign_key` on it is a warning: it is not enforced |
| A new index, `unique` or `__unique_together__` | Made. But a unique one not if there are duplicates: an error in the log, and `save` with that `on_conflict` raises `OperationalError`. Take them away and start again |
| A new CHECK | Added, if no row breaks it and SQLite is 3.53 or later (`sqlite3.sqlite_version`): otherwise a warning, and it is not enforced |
| A field removed | The column stays, with a warning. If it is NOT NULL without a default every `save` fails, also of a row that is there; `update_fields` works |
| A field renamed | It is one removed and one new, without the values. If only capitals change it is the same column |
| Another type, foreign key, primary key, NOT NULL | A warning. The rows stay as they are |
| Another type with the same column in the [table above](#types): `str` to `datetime`, `Decimal` or `list`; `datetime` to `str`. Also `int` to `bool` and back | **Nothing says so**, and the old rows may not be read: rewrite them in a migration |
| An index, `unique`, `__unique_together__` or CHECK removed | It stays, and goes on refusing what it refused, with a warning that says how to drop it in a [migration](#migrations). So does a UNIQUE or a CHECK of a table that you have made, until the class declares it. An index of your own [has no warning](#migrations) |

`strict_schema=True` raises `RuntimeError` in place of the warnings, and of the error for the
duplicates, at each use of the table, and then nothing of the above is done. Where nothing says so,
it says nothing either.

Each class is compared by itself. With two on one table, a field, an index, a `unique` or a CHECK that
only the first declares is for the second one no longer declared: it has the warnings, and with
`strict_schema=True` it raises. Declare them in both, or give `strict_schema=True` only to the
`AsyncDB` of the class that declares them all.

### Migrations

For what only you can say, put files in a folder `migrations` beside the database file:
`001_name.py`, `002_name.py`... with no number missing. Each has `version`, `description` and
`async def upgrade(conn)`.

```python
import asyncio
from dataclasses import dataclass
from pathlib import Path
from esuls import AsyncDB, IdModel, discover_migrations

@dataclass
class User(IdModel):
    fullname: str = ""

@dataclass
class NewUser(IdModel):
    name: str = ""

async def main():
    async with AsyncDB("app.db", "users", User) as db:
        await db.save(User("1", "Alice"))

    Path("migrations").mkdir()
    Path("migrations/001_rename_fullname.py").write_text('''
from sqlalchemy import text

version = 1
description = "users.fullname becomes name"

async def upgrade(conn):
    await conn.execute(text("ALTER TABLE users RENAME COLUMN fullname TO name"))
''')
    assert [step["version"] for step in discover_migrations(Path("migrations"))] == [1]

    async with AsyncDB("app.db", "users", NewUser) as db:
        assert (await db.get_by_id("1")).name == "Alice"
        steps = await db.list_migrations()
        assert [(step["version"], step["applied"]) for step in steps] == [(1, True)]

asyncio.run(main())
```

- They run at the first use of the file, before the table is compared, each once, all in one
  transaction: if one fails nothing of any is left, and every call on the file raises its
  error. One added while the file is in use waits for the next first use of a table,
  outside a `transaction()`; the tables in use go on without it, also if it fails.
- A new file starts from the dataclasses: it takes them all as done, and runs none.
- A migration may not commit, roll back or begin a transaction. Foreign keys are off while it
  runs, so that a table can be rebuilt, and are checked at the end.
- A `.py` file in the folder that begins with a digit and is not named so raises `ValueError`.
- An index whose name is written in one of these files, not only to drop it, is yours, and no warning
  asks to drop it. One made elsewhere is taken for one of esuls if it has the name that esuls gives:
  `idx_<table>_<column>`, or, if it is UNIQUE, any `idx_…_unique` or `uq_…`.
- To take away a UNIQUE or a CHECK of the table rebuild it: `CREATE TABLE new (…)` without it,
  `INSERT INTO new SELECT … FROM users`, `DROP TABLE users`, `ALTER TABLE new RENAME TO users`. The
  indexes that the class declares are made again. A CHECK with a name that no other
  constraint of the table has needs only `ALTER TABLE users DROP CONSTRAINT name`, from SQLite 3.53 on.
- The files in one folder have the same migrations, and one that fails on a file makes it unusable. For
  an index write `DROP INDEX IF EXISTS`, as the warning does. `DROP CONSTRAINT` has nothing like it,
  and a table that is not there cannot be rebuilt: read first
  `SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'users' COLLATE NOCASE`, and do
  nothing if it gives no row, or one without that UNIQUE or CHECK.
- There is no way back but another migration.
- `list_migrations()` is a use of the file as the others: if it is the first it runs them, and all
  are `"applied": True`; one added later is `False` as long as it waits. To look only,
  `discover_migrations(folder)` does not open the file.

## Parameters

`AsyncDB(db_path, table_name, schema_class, *, strict_schema=False, synchronous=None)`

| Parameter | |
|---|---|
| `db_path` | The file, `str` or `Path`. `~` is your home. `":memory:"` raises `ValueError` |
| `table_name` | Letters without accents, digits and `_`, no digit first. The names of the fields too |
| `schema_class` | The dataclass |
| `strict_schema` | Raise where a difference between the table and the dataclass would be a warning in the log, see [above](#when-the-dataclass-changes) |
| `synchronous` | `"NORMAL"` or `"FULL"`, see [above](#what-a-cancellation-a-crash-or-a-power-cut-leaves). `None`: what another `AsyncDB` of the program has given for this file, closed or not, or `"NORMAL"`. It is not kept in the file |

The methods that are not in the tables of [Reading](#reading) and [Writing](#writing):
`transaction(read_only=False)`, `checkpoint(mode="PASSIVE")`, `close()`,
`list_migrations()`, `col(name)`.

| Parameter | Of | |
|---|---|---|
| `record_id` | `get_by_id`, `update_fields`, `delete` | The primary key, if it is one column |
| `**filters` | Reading, `update_many`, `delete_many` | See [Filters](#filters) |
| `order_by` | Reading | Column, `"-column"` or a list. In `aggregate` the keys of the result |
| `limit`, `offset` | `find`, `find_columns`; `aggregate` has `limit` | How many rows, and how many to leave out before them. A `limit` of `None` is no limit, of `0` no rows |
| `columns` | `find_columns` | A list of names |
| `batch_size` | `stream` | Rows read at a time, at least 1 |
| `group_by`, `count`, `count_distinct`, `sum`, `avg`, `min`, `max`, `having` | `aggregate` | See [Sums and groups](#sums-and-groups) |
| `item`, `items` | `save`; `save_batch`, `save_each` | An object of the dataclass; any iterable of them |
| `on_conflict` | `save`, `save_batch`, `save_each` | The unique column, or tuple of them, that says which row to replace. By default the primary key, if it is one column |
| `skip_errors` | `save` | `False`: an [error](#errors) raises. `True`: it gives `False`, and a warning in the log |
| `conn` | Writing | The connection of the `transaction()` to write in |
| `values` | `update_fields`, by name; `update_many`, a dict | The columns to change. Not an `updated_at` that is a `datetime` in `update_fields`: it is always now |
| `max_retries` | Writing | For old callers. The wait has [its limits](#how-long-a-call-can-wait) whatever you give |
| `deprecated_kwargs` | `save_batch` | `skip_errors=True`, deprecated: it is `save_each`, with a `DeprecationWarning`. Any other name raises `TypeError` |
| `read_only` | `transaction` | See [SQL of your own](#sql-of-your-own) |
| `mode` | `checkpoint` | See [Files](#files-close-and-checkpoints) |
| `name` | `col` | A column, for a filter or a value |

A column called `conn` or `max_retries` can be a filter or a value like any other, `None` too: on a table
with a column `conn`, leave `conn=` out to write without a transaction. With one of the four
[bases](#declaring-a-table) an object has `to_dict()`, with values that JSON takes, and the class
`from_dict(data)`, its contrary, but for what the [file](#types) does not give back as it was
either: a set or a tuple comes back as a list, a `Decimal | float` as text.

## Known limits

- A write cancelled while it is being saved may be in the file: see
  [above](#what-a-cancellation-a-crash-or-a-power-cut-leaves).
- In a `transaction()`, a cancellation that comes as a write ends is raised at the next
  write, at the end of the block or where the task waits next. An `asyncio.timeout()`
  entered in between, and that ends there, takes it for its own: the block goes on, and is saved.
- `save_batch` and `save_each` take the list as it is when you call them, but the values of the
  objects as they are when it writes: do not change them before it returns.
- A `Decimal` as primary key: `get_by_id`, `update_fields` and `delete` raise
  `ProgrammingError`, and `1.5` and `1.50` are two keys. Use `find` and `update_many`.
- For `unique`, `__unique_together__` and `on_conflict` a `Decimal` is its text: 9.5 and 9.50 are
  two values. `quantize` it before you save it.
- A `UUID` is compared as text: one written in capitals, or without dashes, is not found with
  the `UUID`. Give `UUID` objects, not text.
- A `date` field is equal to no `datetime`, and comes before each one of its own day, midnight
  too: pass `value.date()`.
- `Decimal | float`, `date | datetime` and the other unions but `int | float` are JSON: a `Decimal` or a
  `date` comes back as text.
- An `Enum` of floats is compared as text: 10.5 is less than 2.5.
- A field declared `bool`, `int` or `float` whose column in the file is TEXT (it was a `str`, or an alias
  up to 0.28; the log says so) is compared as a number, but for `=`, `neq`, `in` and `not_in`: they
  look at the text, and a `10` that something else wrote in a `float` is not found by `x=10`, which
  looks for `10.0`. Rebuild the column. A program that has used the table before that, and is still
  running, finds the right rows, but no index serves its comparisons and its order until it starts
  again.
- `sum` and `avg` of a `float` column with both infinities are `None`.
- `update_many({"n_1": ...}, n=3)` raises `CompileError`: a column with the name of another
  and `_1`. Write the filter as `n__in=[3]`.
- `ROLLBACK TRANSACTION name TO s` in a block is refused, though SQLite takes it: write
  `ROLLBACK TO s`.
- `checkpoint()` in any mode but `"PASSIVE"`, called inside your own `transaction()`, waits 10 s for
  it.
- With `strict_schema=True`, a new field without a default passes the first time, and raises at the
  next start: the table has it nullable. Give it a default, or rebuild the table in a
  migration.

## Upgrading

### From 0.36.0

Or from 0.35.0: 0.36.0 changed nothing in the database, but for when SQLAlchemy
[is loaded](#what-holds-the-event-loop).

| Before | Now | For the old behaviour |
|---|---|---|
| A `save`, a `delete` or an `update_fields` without an expression that had to wait, and about every 10 ms any write, could be written before a `save_batch`, an `update_many`, a `transaction()` or any other write called earlier, or after one called later: on the same row the older value stayed | In the [order of the calls](#loops-threads-processes). So it waits for all those before it, and they count in [its 30 s](#how-long-a-call-can-wait) | No option |
| An index, a `unique`, a `__unique_together__` or a CHECK taken out of the class stayed in the table, and nothing said so. Nor of a UNIQUE or a CHECK of a table made by hand that the class does not declare, nor, with two classes on one table, of what only the other declares | A [warning](#when-the-dataclass-changes) at the first use, and `RuntimeError` with `strict_schema=True`: **a program that has it may not start** | Declare it, in each class of the table, or drop it in a migration as the warning says; or leave `strict_schema` out |
| On a table with a `bool`, `int` or `float` in a [TEXT column](#known-limits), an `AsyncDB` of one class, then one of another, then one of the first again: the last read a `False` as `True`, and compared numbers as text, in the filters of a `delete_many` too | What the class declares, whichever class had the table before | Nothing |
| With `synchronous="FULL"`, what `conn.commit()` had saved in a block that then raised, or was cancelled, had no fsync until a later write: a power cut could undo it | The block ends after that fsync, a cancelled one too | No option |
| A `save`, a `delete`, an `update_fields`, or an `update_many` or `delete_many` of one row, that waited for nobody and raised `CancelledError`, was not in the file: as when an `asyncio.timeout()` ends a loop of them | [It is](#what-a-cancellation-a-crash-or-a-power-cut-leaves), as a `save_batch` or a `save_each` nearly always was | No option: look, or make it one that can be repeated |
| A loop of calls that all fail, for an object of another class, an unknown column, or, with `conn=`, for any error, held the program to its end: no other task ran, and no `asyncio.timeout()` could end it | It [lets them run](#what-holds-the-event-loop) every 10 ms or so, as one of calls that succeed: they may change what your loop looks at, and a timeout or a cancellation may end it halfway | No option |
| `transaction(read_only=True)` accepted `conn.commit()`, `conn.rollback()` and a `COMMIT`, an `END` or a `ROLLBACK` in SQL, and read a newer file after them, and after a `with conn.begin():` | `sqlalchemy.exc.InvalidRequestError`: from them, and from the first `conn.execute()` after a `with conn.begin():`. [See above](#sql-of-your-own) | Take them out; to read what was written since, end the block and open another |
| A CHECK given as text with a `:word` in it, as `CHECK (tag <> ':x')` (not with a letter, a digit, a `_` or a `:` before it, nor a `:` after), on a table made by 0.26 to 0.30, which wrote `CHECK (tag <> 'NULL')`: with SQLite 3.53 or later the right one was added beside it, and only an info line said so | The wrong one is told, or raises, as a CHECK taken out of the class, though the class has not changed. So for a `\:x`, that they wrote `':x'` | Rebuild the table without it, for a `\:x` take the `\` out of the class; or leave `strict_schema` out |
| The rows older than a text field that esuls up to 0.28 had added as an alias, `code: Code = "EUR"`, in a table that a later version had then used with the field declared `str`: declared as the alias again, it read `EUR` | `"EUR"`, with the quotes of the old JSON, as when it was a `str`: they could be of the text itself. No warning says so | If they are not, `UPDATE t SET code = 'EUR' WHERE code = '"EUR"'` |
| A field that esuls had added to a table with rows, as `paid: str = "true"`, and that is a `bool` now, in a file that a class with a `NewType` or a `type X = ...` had used before: with an index on it `count(paid=True)` did not count the rows older than the field, and a `delete` of one raised `database disk image is malformed`. So with some fields that esuls up to 0.28 had added | They are counted, and deleted. One that a UNIQUE or a CHECK of the table refuses with the new value keeps the old: it reads the same, but a filter may not find it, and a warning says so. An index that is already wrong: below | Nothing; take out of the table a CHECK of when the field was a `str` |

**An index left wrong by 0.32 to 0.36**, in the case of the last row. The values in the rows are right, but
that a `str` may have lost its quotes, the ones of the JSON of 0.28. In the background, after the first use
of a table, this version makes its indexes again if one that it happens to read is wrong. It does not read
them all, so once, after that first use, run `PRAGMA integrity_check`. If it reports anything of an index,
such as `row 3 missing from index …`, or if there is one with a `WHERE` on the field, which it may call
good when it is not, stop the programs and run `REINDEX`. If that says `UNIQUE constraint failed`, two
rows have become the same, or were let in, and which to keep is for you to say: `DROP INDEX` that one,
`REINDEX`, delete the row, and make the index again; one that the class declares, the next use makes.
`CHECK constraint failed in …` is of no index: take that CHECK, of when the field was a `str`, out of
the table.

### From 0.34.2

Those above, and this.

| Before | Now | For the old behaviour |
|---|---|---|
| `save(item)`, or with `skip_errors=None`, on an error of the database or for an object of another class: a warning in the log, and `False` | It raises the [error](#errors), as `save(item, conn=conn)` did already | `save(item, skip_errors=True)` |

Look at each `save` of your program that has no `conn=` and does not give `True` or `False` for
`skip_errors`:

- **`skip_errors=None`**, also by position, `db.save(x, None)`, or handed on by a function of yours: it
  was the default, and now it is as `False`.
- **Nothing looks at what it gives.** Where it failed, what you saved was lost and only the log said so.
  Now it raises. The log of the old version says what was lost: search it for
  `save(): DB error (skipped)` and `save(): expected`.
- **`if not await db.save(x)`**, or a count of the `True`: an error does not get there any more. Catch
  it, or write `skip_errors=True`.
- **A loop that went on after a bad row** ends there. Use `save_each`, or `skip_errors=True`.
- **Tasks that work together**, each with its `save`: at the first error a `TaskGroup` cancels the
  others. A `gather` raises it and leaves them at work, but `asyncio.run()` cancels them if it ends before
  they do, as when that error ends the program. What a cancelled task had still to save is not saved.
  With `skip_errors=True` they all go on, as before.
- **A duplicate you expect**: with `skip_errors=True` the row in the file stays as it is, as before.
  With `on_conflict="email"` the new one replaces it.
- **A task that nobody awaits**, `asyncio.create_task(db.save(x))`: the error comes as `Task exception was
  never retrieved`, in the log of `asyncio`.
- **An error that is caught or kept, and that nobody looks at**: nothing says it any more, where the old
  version wrote a warning for each. So with `except Exception: pass`; with
  `gather(…, return_exceptions=True)` and `asyncio.run_coroutine_threadsafe(db.save(x), loop)`, if you do not
  look at what they give; and with the errors of a `gather` after the first. Look at them, or write
  `skip_errors=True`. And look for an exception, no longer for `False`: `all(results)` takes one for a
  success.

### From 0.34.0 or 0.34.1

Those above, and these.

| Before | Now | For the old behaviour |
|---|---|---|
| A field declared `bool`, `int` or `float` whose column in the file is TEXT (it was a `str`, or an alias up to 0.28) came back as text; a `bool` always `True` | It is what the class declares, also in filters and order. The `true` and `false` in a `bool` have become 1 and 0 in the file, once and for all | Declare it `str`: they stay `"1"` and `"0"` |
| On a table with a column named `conn`, `conn=None` was left out: `delete_many(conn=None, n=1)` deleted every row with `n=1`, `update_fields(id, conn=None)` changed nothing | A filter, or a value, as the others | Leave it out |
| A `datetime` or a `date` in a `time` field, and a `time` in a `datetime` field, were saved, and every read of the table raised `ValueError`. In a filter, `clock__lt=datetime(…)`, they were compared as text | StatementError, in a filter too. A row already there still raises: `update_fields(id, …)` or `delete(id)` | Nothing |
| `on_conflict` with two columns each unique by itself, or with half of a primary key of two: `save` gave False and `save_each` 0, with warnings in the log; `save_batch` raised OperationalError | `ValueError` | Nothing |
| `update_fields(id, n=db.col("n") + 1, updated_at=…)` kept the `updated_at` given; without an expression it never did | It is always now | `update_many({…}, id=id)` |
| In the SQL of a block, `COMMIT`, `END` or `ROLLBACK` after a `;` or a U+FEFF, and `ROLLBACK TRANSACTION TO$`, were run: the block was saved, or undone, and then raised | `InvalidRequestError`, as without the `;`, and the block goes on. In a migration, `BEGIN` too, `RuntimeError`: it was `DatabaseError` | `conn.commit()`, `conn.rollback()` |

### From 0.32

Those above, and these. From 0.33.0 to 0.34.1 nothing changed in the database.

| Before | Now | For the old behaviour |
|---|---|---|
| In 0.32 only: `await conn.execute()` ran in a thread and let the other tasks go on | On the event loop, which it holds | No option: `find`, `stream` and `update_many` use a thread |
| Two tasks, each in a `transaction()` on one file and writing to the other's, waited for ever | `database is locked` after 30 s | No option |
| `checkpoint("TRUNCATE")`, `"FULL"`, `"RESTART"` waited 30 s for the reads | 10 s, then `busy` is 1 | Call it again |
| A child process used a file that its parent had open with `sqlite3`, or in a read after `close()` | `RuntimeError` | Close it before the fork, or use `"spawn"` |
| The log lines came from `esuls.db_cli` | From `esuls._db`: a loguru filter on the old name misses them | Filter on `"esuls"` |
| `mock.patch("esuls.db_cli.utcnow")` | It changes nothing | `mock.patch("esuls._db.writing.utcnow")` |
| `from esuls.db_cli import *` gave more than 100 names, `timezone` and `logger` too | The ten public ones | Import the others from where they are |
| `aiosqlite` and `greenlet` were installed with esuls | They are not | Install them, if you use them |

### From 0.28

Or from 0.29, 0.30, 0.31, which had some of these already. Those above, and these. Stop every
process that uses the file before you start the new version: the old one goes on writing the
values its way.

| Before | Now | For the old behaviour |
|---|---|---|
| A `NewType` or `type X = ...` over anything but a number was JSON in the file (`"9.50"` with its quotes), compared as text; a sum gave 0 | As the type it stands for. The first use of the table rewrites the old rows, and the other writes wait for it. The table `_esuls_old_json` in the file remembers what is done | No option. In your own SQL drop the quotes |
| An `Enum` of ints was compared as text: 10 before 2 | As numbers | No option |
| `tuple[Decimal, date]` came back as a list of strings | A list of a `Decimal` and a `date` | Declare it `tuple` |
| A CHECK added to the class of a table that is there was ignored | It is added, and refuses what breaks it. With SQLite before 3.53 it is a warning | Remove it from the class |
| Text that is not a UUID was saved in a `UUID` field, and then every `find` raised | `ValueError` when saving | Declare it `str` |
| `strict_schema=True` said nothing of a missing primary key | It raises | Leave it out, or rebuild the table |
| A `SELECT` in a block saw the rows that the block added while going through it | Its rows are read at once | No option |
