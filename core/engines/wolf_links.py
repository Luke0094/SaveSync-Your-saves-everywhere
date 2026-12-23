"""How a Wolf RPG Editor game ties what its party carries to its variables, read from its events.

The editor's basic system has no command that gives an item: an event calls one of three common events -
"○アイテム増減", "○武器増減", "○防具増減" (items, weapons, armours: more or fewer) - with the thing's number and how
many as its first two arguments. A call names its event by number (command 210) or by name (command 300), and
an argument is either a plain number or the place of a variable. Only the calls whose two arguments are plain
numbers are kept: those say which thing and how many without running the game.

Around such a call, two things say which of the save's values it hangs on:

  * the branches it sits in (command 111, a condition per branch) - kept when a branch tests a value the save
    keeps under a name of its own against a plain number: a normal or spare variable, or a variable of a map
    event ("when Variables / 12 is = 3");
  * what the event sets beside it (command 121, a plain "= number") - how a chest remembers it was opened:
    it gives the item and sets its own variable 0 to 1.

A common event's own variables are its scratch space and are not followed. A game that replaced the basic
system with events of its own makes no such call, and nothing is read for it.
Display only (the save editor's "links from the game's code"): nothing here is ever written anywhere.
"""
import logging
from pathlib import PurePosixPath

from core.engines.wolf_events import read_common_events, read_map_events

logger = logging.getLogger(__name__)

_GIVERS = {"○アイテム増減": "items", "○武器増減": "weapons", "○防具増減": "armors"}
_CONDITION, _SET, _CALL_BY_NUMBER, _CALL_BY_NAME = 111, 121, 210, 300
_BRANCH, _ELSE, _END = 401, 420, 499
_COMMON_BASE = 500000          # (a call by number names the common event n as 500000 + n)
_VARIABLE_FROM = 1000000       # (an argument this large is the place of a variable, not a number)
_TESTS = {0: ">", 1: "≥", 2: "=", 3: "≤", 4: "<", 5: "≠"}
_PICTURES = (".png", ".jpg", ".jpeg", ".bmp", ".gif")
_BESIDE = 6                    # how many commands away a "= number" still belongs to a hand-out
_USES_PER_VALUE = 200
_CACHE_KEEP = 4
_CACHE = {}


def _event_name(name: str, number) -> str:
    """What to call a map's event: its name; the file of its picture when the name is that picture's path
    ("CharaChip/chest.png", what the editor leaves on an event nobody named); its number without either."""
    name = (name or "").strip()
    if name.lower().endswith(_PICTURES):
        name = PurePosixPath(name.replace("\\", "/")).stem
    return name or f"#{number}"


def _value(ref: int, here):
    """What the save calls the variable an event writes as *ref*, or None for one it keeps no name for:
    ("variables", n), ("spare", set, n), ("events", map, event, k). *here* is (map, event) inside a map
    event, None elsewhere."""
    if 2000000 <= ref < 2100000:
        return ("variables", ref - 2000000)
    if 2100000 <= ref < 3000000:
        return ("spare", (ref - 2000000) // 100000, ref % 100000)
    if here is not None and here[0] is not None:
        if 1100000 <= ref < 1100010:
            return ("events", here[0], here[1], ref - 1100000)
        if 1000000 <= ref < 1100000:
            return ("events", here[0], (ref - 1000000) // 10, ref % 10)
    return None


def _plain(number: int) -> bool:
    return -_VARIABLE_FROM < number < _VARIABLE_FROM


def _handouts(commands, by_number: dict, here):
    """(table, number, amount, when, then) of each call in *commands* that hands out a thing in plain numbers:
    *when* the conditions it sits under, ((value, "= 1"), ...); *then* what the event sets beside it,
    ((value, number), ...)."""
    pending = {}           # indent of a condition -> its branches' tests, [(value, test) | None]
    open_at = {}           # indent of a branch's commands -> the test it is under
    for index, (code, args, indent, texts) in enumerate(commands):
        for deeper in [d for d in open_at if d > indent]:
            del open_at[deeper]
        if code == _CONDITION and args:
            tests = []
            for b in range(args[0] & 0x0F):
                triple = args[1 + 3 * b:4 + 3 * b]
                test = None
                if len(triple) == 3 and triple[2] in _TESTS and _plain(triple[1]):
                    value = _value(triple[0], here)
                    if value is not None:
                        test = (value, f"{_TESTS[triple[2]]} {triple[1]}")
                tests.append(test)
            pending[indent] = tests
            continue
        if code in (_BRANCH, _ELSE):
            tests = pending.get(indent)
            test = None
            if code == _BRANCH and tests and args and 1 <= args[0] <= len(tests):
                test = tests[args[0] - 1]
            open_at[indent + 1] = test
            continue
        if code == _END:
            pending.pop(indent, None)
            open_at.pop(indent + 1, None)
            continue
        if code == _CALL_BY_NUMBER and args:
            table = by_number.get(args[0] - _COMMON_BASE)
        elif code == _CALL_BY_NAME and texts:
            table = _GIVERS.get(texts[0])
        else:
            continue
        if table is None or len(args) < 4 or (args[1] & 0x0F) < 2:
            continue
        thing, amount = args[2], args[3]
        if not (0 <= thing < _VARIABLE_FROM and amount and _plain(amount)):
            continue
        when = tuple(test for depth, test in sorted(open_at.items()) if test is not None and depth <= indent)
        # (what the event sets right beside it, in the same stretch of commands: a few steps back and forth,
        # while nothing shallower is met - further away it is another matter of a long scene)
        then = []
        for step in (-1, 1):
            j = index + step
            while 0 <= j < len(commands) and abs(j - index) <= _BESIDE and commands[j][2] >= indent:
                c_code, c_args, c_indent, _t = commands[j]
                if c_code == _SET and c_indent == indent and len(c_args) >= 4 and c_args[2] == 0 \
                        and c_args[3] == 0 and _plain(c_args[1]):
                    value = _value(c_args[0], here)
                    if value is not None and (value, c_args[1]) not in then:
                        then.append((value, c_args[1]))
                j += step
        yield table, thing, amount, when, tuple(then)


def _key(game) -> tuple:
    return (str(game.folder).lower(),) + tuple(game.stamp("BasicData")) + tuple(game.stamp("MapData"))


def cached_links(game):
    """What read_links answered for *game*'s data as it is now, or None when it was not read yet."""
    try:
        return _CACHE.get(_key(game))
    except OSError:
        return None


def _map_numbers(game) -> dict:
    """{a map file's name, lowered: the map's number} from the game's system database (its first type lists the
    maps, each row's first text the file): what ties a map event to its variables in a save."""
    from core.save_editor.crypt.wolf import _project_encoding, read_dat
    try:
        project = game.read("BasicData/SysDatabase.project")
        data = game.read("BasicData/SysDatabase.dat")
        if not project or not data:
            return {}
        files = read_dat(data, _project_encoding(project))[0][1]
    except Exception as e:                     # display only: never fatal
        logger.debug(f"Could not read the maps' list of {game.folder}: {type(e).__name__}: {e}")
        return {}
    out = {}
    for number, name in enumerate(files):
        stem = PurePosixPath((name or "").replace("\\", "/")).name.lower()
        if stem and stem not in out:
            out[stem] = number
    return out


def read_links(game) -> dict:
    """{"things": {(table, number): [place]}, "values": {value: [use]}} for *game* (core.engines.wolf_archive
    .WolfData, loose files or its archives), {} when its events hand out nothing through the basic system.

    A place is where an event gives (amount > 0) or takes an item, a weapon or an armour: {"amount", "where":
    "Dungeon · 宝箱", "times", "when": ((value, "= 1"), ...), "then": ((value, 1), ...)} - see _handouts. A use
    is the same seen from a value: {"thing": (table, number), "amount", "where", "rel": "when" | "then",
    "test": "= 1" | "", "number": what it is set to}. In the game's own order: common events, then maps."""
    key = _key(game)
    if key in _CACHE:
        return _CACHE[key]
    things, values = {}, {}

    def note(table, thing, amount, when, then, where):
        places = things.setdefault((table, thing), [])
        for place in places:
            if place["where"] == where and place["amount"] == amount and place["when"] == when \
                    and place["then"] == then:
                place["times"] += 1
                return
        places.append({"amount": amount, "where": where, "times": 1, "when": when, "then": then})
        for value, test in when:
            uses = values.setdefault(value, [])
            if len(uses) < _USES_PER_VALUE:
                uses.append({"thing": (table, thing), "amount": amount, "where": where, "rel": "when", "test": test})
        for value, number in then:
            uses = values.setdefault(value, [])
            if len(uses) < _USES_PER_VALUE:
                uses.append({"thing": (table, thing), "amount": amount, "where": where, "rel": "then",
                             "test": "", "number": number})

    by_number = {}
    try:
        data = game.read("BasicData/CommonEvent.dat")
        commons = read_common_events(data) if data else []
    except Exception as e:                     # display only: never fatal
        logger.debug(f"Could not read the common events of {game.folder}: {type(e).__name__}: {e}")
        commons = []
    for number, name, _commands in commons:
        if name in _GIVERS:
            by_number[number] = _GIVERS[name]
    for number, name, commands in commons:
        if name in _GIVERS:
            continue                           # (the three events themselves)
        for table, thing, amount, when, then in _handouts(commands, by_number, None):
            note(table, thing, amount, when, then, name or f"#{number}")
    numbers = _map_numbers(game)
    maps = 0
    for rel in game.names("MapData"):
        if not rel.lower().endswith(".mps"):
            continue
        try:
            data = game.read(rel)
            events = read_map_events(data) if data else []
        except Exception as e:
            logger.debug(f"Could not read the events of {rel}: {type(e).__name__}: {e}")
            continue
        maps += 1
        file = PurePosixPath(rel.replace("\\", "/"))
        map_number = numbers.get(file.name.lower())
        for number, name, pages in events:
            where = f"{file.stem} · {_event_name(name, number)}"
            for commands in pages:
                for table, thing, amount, when, then in _handouts(commands, by_number, (map_number, number)):
                    note(table, thing, amount, when, then, where)
    found = {"things": things, "values": values} if things else {}
    if len(_CACHE) >= _CACHE_KEEP:
        _CACHE.clear()
    _CACHE[key] = found
    logger.info(f"Read where a Wolf RPG game hands out {len(things)} things, tied to {len(values)} of its "
                f"variables: {len(commons)} common events, {maps} maps")
    return found
