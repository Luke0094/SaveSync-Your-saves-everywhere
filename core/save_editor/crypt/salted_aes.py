"""SaveSync — "Encrypted" + Base64(HMAC | IV | AES-CBC) saves.

A way some Unity games seal a JSON save (seen in a LitJson game): the text ``Encrypted`` followed by the Base64 of

    HMAC-SHA256(key, IV | CT) [32] | IV [16] | CT = AES-256-CBC(key, IV, PKCS7(UTF-8 JSON))

with the key derived by PBKDF2-HMAC-SHA256 from a password and salt fixed in the game's code. The IV is random per
save and the game takes any; the MAC is checked on load, a file that fails it is refused by the game ("tampering").

Which password and salt is a property of the game, not of the file: the RECIPES below hold the ones known, and a
file is recognised only when one of them verifies its MAC - a check that cannot pass by chance, so it doubles as
detection. A recipe also names the values its game keeps XOR-ed with a constant (so that a memory scanner does not
find them): shown and written as the number they stand for.
"""
import base64
import binascii
import hashlib
import hmac
from dataclasses import dataclass, field

PREFIX = b"Encrypted"
_MAC, _IV = 32, 16


class SealError(Exception):
    pass


@dataclass(frozen=True, eq=False)       # (by identity: each recipe is one object, and a cache key)
class Recipe:
    password: bytes
    salt: bytes
    iterations: int
    # JSON path (tuple of keys) -> the int32 constant the stored number is XOR-ed with.
    xor_fields: dict = field(default_factory=dict)


RECIPES = (
    # Password "Encrypt"; the salt is computed at run time by the game's code (not a literal anywhere in it).
    Recipe(password=b"Encrypt", salt=bytes.fromhex("040841204924006d"), iterations=10000,
           xor_fields={("PlayerStatusData", "money"): 0x2B8F3B05,
                       ("PlayerStatusData", "lust"): 0x2B8F3B05,
                       ("PlayerStatusData", "ammo"): 0x2B8F3B05,
                       ("PlayerStatusData", "medicineNum"): 0x2B8F3B05}),
)

_KEYS: dict = {}


def _key(recipe: Recipe) -> bytes:
    key = _KEYS.get(recipe)
    if key is None:
        key = _KEYS[recipe] = hashlib.pbkdf2_hmac("sha256", recipe.password, recipe.salt, recipe.iterations, 32)
    return key


def _blob(data: bytes):
    """The MAC, IV and ciphertext of a sealed file, or None when it is not one."""
    if not data.startswith(PREFIX):
        return None
    try:
        blob = base64.b64decode(data[len(PREFIX):].strip(), validate=True)
    except (binascii.Error, ValueError):
        return None
    if len(blob) < _MAC + _IV + 16 or (len(blob) - _MAC - _IV) % 16:
        return None
    return blob[:_MAC], blob[_MAC:_MAC + _IV], blob[_MAC + _IV:]


def recipe_of(data: bytes):
    """The known recipe whose key verifies this file's MAC, or None."""
    parts = _blob(data)
    if parts is None:
        return None
    mac, iv, ct = parts
    for recipe in RECIPES:
        if hmac.compare_digest(hmac.new(_key(recipe), iv + ct, hashlib.sha256).digest(), mac):
            return recipe
    return None


def open_sealed(data: bytes):
    """(plaintext, recipe, IV) of a sealed file. SealError when no known recipe opens it."""
    parts = _blob(data)
    if parts is None:
        raise SealError("not an \"Encrypted\" + Base64 AES save")
    recipe = recipe_of(data)
    if recipe is None:
        raise SealError("an \"Encrypted\" AES save, but its key is not one SaveSync knows")
    _mac, iv, ct = parts
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    dec = Cipher(algorithms.AES(_key(recipe)), modes.CBC(iv)).decryptor()
    padded = dec.update(ct) + dec.finalize()
    try:
        unpad = padding.PKCS7(128).unpadder()
        plain = unpad.update(padded) + unpad.finalize()
    except ValueError as e:
        raise SealError("the save's padding is broken") from e
    return plain, recipe, iv


def seal(plain: bytes, recipe: Recipe, iv: bytes) -> bytes:
    """*plain* sealed as the game seals it (same IV given back: an untouched save rebuilds byte for byte)."""
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    key = _key(recipe)
    pad = padding.PKCS7(128).padder()
    padded = pad.update(plain) + pad.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ct = enc.update(padded) + enc.finalize()
    mac = hmac.new(key, iv + ct, hashlib.sha256).digest()
    return PREFIX + base64.b64encode(mac + iv + ct)


def to_int32(value: int) -> int:
    value &= 0xFFFFFFFF
    return value - (1 << 32) if value & 0x80000000 else value
