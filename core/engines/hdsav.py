"""SaveSync — .hdsav saves: a Unity game's own binary save, written with a big-endian BinaryWriter.

Nothing in the file names its fields: the layout below follows the game's save code field by field (as its compiled
.NET code writes them). Integers and doubles are big-endian; "UTF" is a u16 length and Java's
modified UTF-8, "S8" an i32 length and UTF-8; enums are i16 except where noted.

    header version i32 (5) | timestamp i64 (DateTime.ToBinary) | player name S8 | game version S8
    quests done i32 | quests total i32 | wake-up location i32 | sticky quests | time | location i32
    thumbnail (i32 length + PNG) | the game state (version i32 = 3) | the scene being read (optional)

The game state holds, for every location and every character, a list of named variables (name UTF, value double:
MONEY, INVENTORY_*, LOVE, OBEDIENCE, ACCESSIBLE ...) - what a player edits. The game opens its save file without
truncating it, so a save shorter than the one it replaced is followed by the old one's bytes: they are not part of
the save (the game stops reading at its end) and are not written back.
"""
import io
import struct

# ------------------------------------------------------------------ enums (the game's own enums)
CHARACTER_TYPE = {0: 'NARR', 1: 'UNCLE', 2: 'MAIN', 3: 'SEC', 4: 'MAID', 5: 'TG', 6: 'GUEST', 7: 'SIS', 8: 'FARM', 9: 'THIEF', 10: 'PROF', 11: 'SLUT', 12: 'SLUT_MOM', 13: 'SIS_DAD', 14: 'SIS_MOM', 15: 'ERIS', 16: 'CAT', 17: 'FOE', 18: 'BG', 19: 'ES', 20: 'ESJOURNAL', 21: 'HELENA', 22: 'FANG', 23: 'ZENA', 24: 'RUE', 25: 'LYRA', 26: 'LEADER_BLUE', 27: 'LEADER_RED', 28: 'LEADER_GREEN', 29: 'THIEF_MOM', 30: 'TG_MOM', 31: 'LETHE'}
LOCATION_TYPE = {0: 'AWAY', 1: 'OTHER', 2: 'LEISURE_CENTER', 3: 'LEISURE_OUTDOOR_SHOWER', 4: 'LEISURE_BEACH', 5: 'LEISURE_SAUNA', 6: 'LEISURE_POOL', 7: 'HARBOR_DOCKS', 8: 'HARBOR_OFFICE_HALLWAY', 9: 'HARBOR_OFFICE', 10: 'HOTEL_LOBBY', 11: 'HOTEL_MC_ROOM', 12: 'HOTEL_KITCHEN', 13: 'HOTEL_SIDE_ROOM', 14: 'HOTEL_FLOOR_2', 15: 'HOTEL_MAID_ROOM', 16: 'HOTEL_SECRETARY_ROOM', 17: 'HOTEL_TG_ROOM', 18: 'HOTEL_FLOOR_3', 19: 'HOTEL_FARM_ROOM', 20: 'HOTEL_SLUT_ROOM', 21: 'HOTEL_THIEF_ROOM', 22: 'HOTEL_FLOOR_4', 23: 'HOTEL_GUEST_ROOM', 24: 'HOTEL_SIS_ROOM', 25: 'HOTEL_PROF_ROOM', 26: 'FARM_FIELDS', 27: 'FARM_BARN', 28: 'TOWN_SQUARE', 29: 'TOWN_SHOP', 30: 'TOWN_CAFE', 31: 'TOWN_CLOTHING_STORE', 32: 'TOWN_BANK', 33: 'TOWN_BAR', 34: 'TOWN_CLUB', 35: 'FOREST_ENTRANCE', 36: 'FOREST_PATH_A', 37: 'FOREST_PATH_B', 38: 'FOREST_PATH_C', 39: 'FOREST_PATH_D', 40: 'FOREST_CLEARING', 41: 'FOREST_RESEARCH_FACILITY', 42: 'FOREST_HIDEOUT', 43: 'MAP', 44: 'HARBOR_DOCTOR', 45: 'PARIS_MAP', 46: 'PARIS_COMMON_ROOM', 47: 'PARIS_BEDROOM', 48: 'PARIS_CHANGING_ROOM', 49: 'PARIS_POOL', 50: 'HOTEL_FLOOR_5', 51: 'HOTEL_FOE_ROOM', 52: 'HOTEL_BG_ROOM', 53: 'HOTEL_ES_ROOM', 54: 'OG_CORRIDOR', 55: 'OG_ES_ROOM', 56: 'OG_CAFETERIA', 57: 'OG_BATHROOM', 58: 'OG_LAB', 59: 'OG_LIBRARY', 60: 'FOREST_HACKER_ROOM', 61: 'IL_MAP', 62: 'IL_HOUSE_BEDROOM', 63: 'IL_HOUSE_LIVINGROOM', 64: 'IL_UNI_CAMPUS', 65: 'IL_UNI_DEANSOFFICE', 66: 'IL_UNI_OFFICESPACE', 67: 'IL_STREET_OUTSIDE', 68: 'IL_STREET_BEHINDSTORE', 69: 'IL_STREET_STORE', 70: 'IL_UNI_HALLWAY', 71: 'IL_UNI_LECTURE_HALL', 72: 'IL_UNI_DORMS', 73: 'HOTEL_WING_ROOM_A', 74: 'HOTEL_WING_HELENA_ROOM', 75: 'HOTEL_WING_FANG_ROOM', 76: 'HOTEL_WING_ES_ROOM', 77: 'HOTEL_WING_RUE_ROOM', 78: 'HOTEL_WING_LYRA_ROOM', 79: 'HOTEL_WING_ZENA_ROOM', 80: 'HOTEL_WING_YARD', 81: 'HOTEL_WING_GYM', 82: 'HOTEL_WING_EXERCISE_STUDIO', 83: 'HOTEL_WING_LIBRARY'}
OUTFIT_CATEGORY = {0: 'ALL_PURPOSE', 1: 'UNDERWEAR', 2: 'SWIMWEAR', 3: 'DAYLY'}
# DateTime.ToBinary(): bits 62-63 = Kind (2 = Local, stored as UTC ticks); ticks = v & 0x3FFFFFFFFFFFFFFF since 0001-01-01
DAYTIMES_SIMPLE = {0: 'MORNING', 1: 'DAY', 2: 'EVENING', 3: 'NIGHT'}
SCHEDULE_REPEAT = {0: 'ONCE', 1: 'WEEKLY'}


# ------------------------------------------------------------------ java modified UTF-8
def mutf8_encode(s):
    out = bytearray()
    u16 = s.encode('utf-16-le', 'surrogatepass')
    for i in range(0, len(u16), 2):
        c = u16[i] | (u16[i + 1] << 8)
        if 1 <= c <= 0x7F:
            out.append(c)
        elif c > 0x7FF:
            out += bytes((0xE0 | (c >> 12) & 0x0F, 0x80 | (c >> 6) & 0x3F, 0x80 | c & 0x3F))
        else:
            out += bytes((0xC0 | (c >> 6) & 0x1F, 0x80 | c & 0x3F))
    return bytes(out)


def mutf8_decode(b):
    units = []
    i = 0
    n = len(b)
    while i < n:
        c = b[i]
        if c < 0x80:
            units.append(c); i += 1
        elif c & 0xE0 == 0xC0:
            units.append(((c & 0x1F) << 6) | (b[i + 1] & 0x3F)); i += 2
        elif c & 0xF0 == 0xE0:
            units.append(((c & 0x0F) << 12) | ((b[i + 1] & 0x3F) << 6) | (b[i + 2] & 0x3F)); i += 3
        else:
            raise ValueError('bad modified-utf8 byte %02x' % c)
    raw = b''.join(struct.pack('<H', u) for u in units)
    return raw.decode('utf-16-le', 'surrogatepass')


class JStr(str):
    """str that remembers the exact bytes it was read from."""
    raw = None


# ------------------------------------------------------------------ stream helpers
class R:
    def __init__(self, data, pos=0, end=None):
        self.d = data
        self.p = pos
        self.end = len(data) if end is None else end

    def take(self, n):
        if self.p + n > self.end:
            raise EOFError('need %d bytes at 0x%x (end 0x%x)' % (n, self.p, self.end))
        b = self.d[self.p:self.p + n]
        self.p += n
        return b

    def unpack(self, fmt):
        sz = struct.calcsize(fmt)
        return struct.unpack(fmt, self.take(sz))[0]


# ------------------------------------------------------------------ combinators
class T:
    def read(self, r):
        raise NotImplementedError

    def write(self, w, v):
        raise NotImplementedError


class Prim(T):
    def __init__(self, fmt):
        self.fmt = fmt

    def read(self, r):
        return r.unpack(self.fmt)

    def write(self, w, v):
        w.write(struct.pack(self.fmt, v))


I32, I64, I16, U8, F64 = Prim('>i'), Prim('>q'), Prim('>h'), Prim('>B'), Prim('>d')


class Bool(T):
    def read(self, r):
        b = r.take(1)[0]
        if b not in (0, 1):
            raise ValueError('bool byte %d at 0x%x' % (b, r.p - 1))
        return bool(b)

    def write(self, w, v):
        w.write(b'\x01' if v else b'\x00')


BOOL = Bool()


class JUTF(T):
    """BeBinaryWriter.WriteUTF: u16 BE byte length + Java modified UTF-8."""

    def read(self, r):
        n = r.unpack('>H')
        raw = r.take(n)
        s = JStr(mutf8_decode(raw))
        s.raw = raw
        return s

    def write(self, w, v):
        raw = v.raw if isinstance(v, JStr) and v.raw is not None and mutf8_decode(v.raw) == v else mutf8_encode(v)
        if len(raw) > 0xFFFF:
            raise ValueError('string too long')
        w.write(struct.pack('>H', len(raw)) + raw)


UTF = JUTF()


class SUTF8(T):
    """BeBinaryWriter.WriteStringUTF8: i32 BE byte length + UTF-8."""

    def read(self, r):
        n = r.unpack('>i')
        raw = r.take(n)
        s = JStr(raw.decode('utf-8'))
        s.raw = raw
        return s

    def write(self, w, v):
        raw = v.raw if isinstance(v, JStr) and v.raw is not None and v.raw.decode('utf-8') == v else v.encode('utf-8')
        w.write(struct.pack('>i', len(raw)) + raw)


STR8 = SUTF8()


class Bytes32(T):
    def read(self, r):
        return r.take(r.unpack('>i'))

    def write(self, w, v):
        w.write(struct.pack('>i', len(v)) + v)


class Struct(T):
    def __init__(self, name, *fields):
        self.name = name
        self.fields = fields  # (name, T) or (name, callable(dict)->T|None)

    def read(self, r):
        d = {}
        for fname, ft in self.fields:
            t = ft(d) if not isinstance(ft, T) else ft
            if t is None:
                continue
            d[fname] = t.read(r)
        return d

    def write(self, w, d):
        for fname, ft in self.fields:
            t = ft(d) if not isinstance(ft, T) else ft
            if t is None:
                continue
            t.write(w, d[fname])


class List32(T):
    def __init__(self, elem):
        self.elem = elem

    def read(self, r):
        n = r.unpack('>i')
        if n < 0 or n > 1000000:
            raise ValueError('bad count %d at 0x%x' % (n, r.p - 4))
        return [self.elem.read(r) for _ in range(n)]

    def write(self, w, v):
        w.write(struct.pack('>i', len(v)))
        for x in v:
            self.elem.write(w, x)


class Lazy(T):
    def __init__(self, fn):
        self.fn = fn

    def read(self, r):
        return self.fn().read(r)

    def write(self, w, v):
        self.fn().write(w, v)


class Nested(T):
    """i32 length + bytes holding another complete save stream (a scene's rollback point)."""

    def __init__(self, inner):
        self.inner = inner

    def read(self, r):
        n = r.unpack('>i')
        start = r.p
        raw = r.take(n)
        try:
            sub = R(r.d, start, start + n)
            v = self.inner().read(sub)
            if sub.p != start + n:
                raise ValueError('nested parse consumed %d of %d' % (sub.p - start, n))
            return {'parsed': v}
        except Exception as e:  # keep opaque if it fails
            return {'raw': raw, 'error': str(e)}

    def write(self, w, v):
        if 'parsed' in v:
            b = io.BytesIO()
            self.inner().write(b, v['parsed'])
            data = b.getvalue()
        else:
            data = v['raw']
        w.write(struct.pack('>i', len(data)) + data)


class Opt(T):
    """bool flag; value follows when true"""

    def __init__(self, inner):
        self.inner = inner

    def read(self, r):
        return self.inner.read(r) if BOOL.read(r) else None

    def write(self, w, v):
        BOOL.write(w, v is not None)
        if v is not None:
            self.inner.write(w, v)


class Exts(T):
    """Status extensions: i32 count, then ext[i] for i < count."""

    def __init__(self, *types):
        self.types = types

    def read(self, r):
        n = r.unpack('>i')
        if n > len(self.types):
            raise ValueError('unexpected %d status extensions at 0x%x' % (n, r.p - 4))
        return [self.types[i].read(r) for i in range(n)]

    def write(self, w, v):
        w.write(struct.pack('>i', len(v)))
        for i, x in enumerate(v):
            self.types[i].write(w, x)


class Empty(T):
    def read(self, r):
        return {}

    def write(self, w, v):
        pass


# ------------------------------------------------------------------ game classes
SAbsTime = Struct('SAbsTime', ('day', I32), ('hour', I32))                    # SAbsDay.day, SDayHour.hour
ProgressState = Struct('ProgressState', ('major', I32), ('minor', I32))
Progress = Struct('Progress', ('head', I16), ('version', ProgressState))       # head: CharacterType (int16)
ProgressCompletion = Struct('ProgressCompletion', ('timesCompleted', I32), ('lastTimeCompleted', SAbsTime),
                            ('lastTimeStarted', SAbsTime))
ProgressCompletionManager = Struct('ProgressCompletionManger', ('VERSION', U8),
                                   ('completed', List32(Struct('kv', ('key', UTF), ('value', ProgressCompletion)))))
StatusManager = List32(Struct('var', ('name', UTF), ('value', F64)))           # Dictionary<VarType,CVar>
RenderTagName = Struct('RenderTagName', ('VERSION', U8), ('name', UTF))
RenderTagCompositeOther = Struct('RenderTagCompositeOther', ('VERSION', U8), ('otherTags', List32(RenderTagName)))
OutfitType = Struct('OutfitType', ('VERSION', U8), ('outfitName', UTF))
Activity = Struct('Activity', ('VERSION', U8), ('activityName', UTF), ('canBeTalkedTo', BOOL))
RenderTagCharacter = Struct('RenderTagCharacter', ('character', I16), ('activity', Activity),
                            ('otherTags', RenderTagCompositeOther), ('categories', List32(I16)),
                            ('SpecificOutfits', List32(OutfitType)), ('allOutfits', List32(OutfitType)))
LocationActivity = Struct('LocationActivity', ('locationTag', I16), ('charTag', RenderTagCharacter),
                          ('ScheduleEditorReference', BOOL))
SDayTime = Struct('SDayTime', ('weekday', U8), ('hour', I32))
SHourInterval = Struct('SHourInterval', ('start', SDayTime), ('end', SDayTime))
ScheduleHourSpan = Struct('ScheduleHourSpan', ('VERSION', U8), ('locAct', LocationActivity), ('priority', I32),
                          ('span', SHourInterval))
ScheduledEvent = Struct('ScheduledEvent', ('VERSION', U8), ('Name', UTF), ('repeatType', I16),
                        ('span', ScheduleHourSpan), ('Priority', I32))
ScheduledTimedEvent = Struct('ScheduledTimedEvent', ('VERSION', U8), ('name', UTF), ('locationActivity', LocationActivity),
                             ('priority', I32), ('hoursFromNow', I32), ('workDaysFromNow', I32),
                             ('onWorkDayStartHour', I32), ('durationHours', I32), ('possibleDaytimes', List32(I16)))
ScheduledTimedEventTriggered = Struct('ScheduledTimedEventTriggered', ('VERSION', U8), ('time', SAbsTime),
                                      ('timedEvent', ScheduledTimedEvent))
CharacterScheduleAssignment = Struct('CharacterScheduleAssignment', ('active', BOOL), ('scheduleName', UTF))
CharacterScheduleManager = Struct('CharacterScheduleManager', ('VERSION', U8),
                                  ('schedules', List32(CharacterScheduleAssignment)),
                                  ('scheduledEvents', List32(ScheduledEvent)),
                                  ('scheduledTimedEvents', List32(ScheduledTimedEventTriggered)))
CharacterStatus = Struct('CharacterStatus', ('VERSION', U8), ('CurrentLocationActivity', LocationActivity),
                         ('nickname', UTF), ('characterScheduleManager', CharacterScheduleManager),
                         ('namesBy', List32(Struct('kv', ('key', I16), ('name', UTF)))))
MainCharacterStatus = Struct('MainCharacterStatus', ('forename', UTF), ('lastname', UTF),
                             ('mainCharacterLocation', I32))
LocationEntry = Struct('Location', ('type', I32), ('dataSaveVersion', I32), ('statusManager', StatusManager),
                       ('extensions', Exts(Empty())))                          # LocationStatus writes nothing
CharacterEntry = Struct('Character', ('type', I32), ('dataSaveVersion', I32), ('statusManager', StatusManager),
                        ('extensions', Exts(CharacterStatus, MainCharacterStatus)))
Voucher = Struct('Voucher', ('VERSION', U8), ('progress', Progress), ('time', SAbsTime))
GameState = Struct('GameState', ('VERSION', I32), ('currentTime', SAbsTime),
                   ('ProgressCompletionManager', ProgressCompletionManager),
                   ('locations', List32(LocationEntry)), ('characters', List32(CharacterEntry)),
                   ('vouchers', List32(Voucher)),
                   ('savestates', List32(Struct('kv', ('key', Progress),
                                                ('rollback', Nested(lambda: SaveStream))))))
NodeNavigator = Struct('NodeNavigator', ('sceneId', Progress), ('nodeIndex', I32), ('textIndex', I32))
SaveStream = Struct('SaveStream', ('headerVersion', I32), ('timestamp', I64), ('mainName', STR8),
                    ('gameVersion', STR8), ('questsCompleted', I32), ('questsTotal', I32),
                    ('wakeUpLocation', I32), ('stickyQuests', List32(Progress)), ('time', SAbsTime),
                    ('currentLocation', I32), ('thumbnailPng', Bytes32()), ('gameState', GameState),
                    ('sceneNavigator', Opt(NodeNavigator)))


def parse(data):
    r = R(data)
    v = SaveStream.read(r)
    return v, r.p


def build(v):
    b = io.BytesIO()
    SaveStream.write(b, v)
    return b.getvalue()


class HdsavError(Exception):
    pass


SUPPORTED = {"header": 5, "state": 3, "schedule": 1}


def _check_versions(v):
    if v.get("headerVersion") != SUPPORTED["header"]:
        raise HdsavError(f"save version {v.get('headerVersion')} is not one SaveSync reads (only {SUPPORTED['header']})")
    gs = v["gameState"]
    if gs.get("VERSION") != SUPPORTED["state"]:
        raise HdsavError(f"game-state version {gs.get('VERSION')} is not one SaveSync reads")
    for c in gs["characters"]:
        for ext in c["extensions"][:1]:
            if ext["characterScheduleManager"]["VERSION"] != SUPPORTED["schedule"]:
                raise HdsavError("a character's schedule is in a version SaveSync does not read")


def loads(data: bytes):
    """(the save as nested dicts and lists, where it ends). HdsavError when it is not one SaveSync reads."""
    if len(data) < 12 or struct.unpack_from(">i", data, 0)[0] != SUPPORTED["header"]:
        raise HdsavError("not a .hdsav save in a version SaveSync reads")
    try:
        v, end = parse(data)
    except (EOFError, ValueError, struct.error, UnicodeDecodeError) as e:
        raise HdsavError(f"the save does not read: {e}") from e
    _check_versions(v)
    return v, end


def character_name(code: int) -> str:
    return CHARACTER_TYPE.get(code, f"character {code}")


def location_name(code: int) -> str:
    return LOCATION_TYPE.get(code, f"location {code}")
