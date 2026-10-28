# SPDX-License-Identifier: GPL-2.0-or-later
"""Integration tests for the arp freeze of the Deluge community firmware.

The arp freeze (FREEZE on the arpeggiator's PATTERN menu) replaces a clip's notes with what its arpeggiator plays.
It isn't in a firmware release yet, so these tests only run with a firmware given explicitly, and skip otherwise.

The fixture song ARPTEST has a synth clip of one bar (384 ticks) holding C4, E4 and G4 for the whole bar, with the
arpeggiator on: up, 2 octaves, synced to 16ths, gate as saved by the default synth (about 42 %). The other test songs
are made from it: other sync rates, clips played reversed or ping-pong, rows with their own length or direction,
automation, other gates, glide, the locked randomizer, fill notes, muted rows, another key, chords, arrangement
instances, a MIDI clip, and kits (one drum per row, made from the fixture's synth sound, with the kit arpeggiator set
as the synth's).

Each test loads its song in a fresh emulator, freezes through the arp pattern menu, saves the song (the Deluge
suggests the name "<song> 2") and checks the saved notes and layout. Popups (Arp frozen, or why freezing was refused)
are read on the 7-segment display the firmware can draw on the OLED.

Environment:
    ARP_FREEZE_FIRMWARE    firmware with the arp freeze (required, the tests skip without it)
    DELUGEMU_QEMU_BIN  qemu-system-arm to use, default this repo's build (or the bin/ of a release bundle)

The SD card is a folder, so mtools and dosfstools are needed (see scripts/mksd.sh).

Run from the repo root:
    ARP_FREEZE_FIRMWARE=path/to/deluge.bin python3 tests/arp_freeze/test_arp_freeze.py -v
"""

import math
import os
import re
import shutil
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
QEMU = os.environ.get("DELUGEMU_QEMU_BIN", os.path.join(REPO, "qemu", "build", "qemu-system-arm"))
FIRMWARE = os.environ.get("ARP_FREEZE_FIRMWARE", "")
sys.path.insert(0, os.path.join(REPO, "pylib"))

from delugemu import Control, DelugeSession, display  # noqa: E402

SHIFT = (8, 0)  # Matrix positions of buttons, for raw events (hold() and pad() share the pointer)
LEARN = (7, 0)
AFFECT_ENTIRE = (3, 0)
BACK = (7, 1)
ARP_MODE_PAD = (11, 4)  # SHIFT + this pad opens the arpeggiator menu
STEP = 24  # Ticks per 16th
BAR = 16 * STEP
C, E, G = 60, 64, 67
GATE = 0xEB851EA5  # The arp gate of the fixture's synth
SYNC_TYPE_TRIPLET = 10
SYNC_TYPE_DOTTED = 19
CURSOR = (130, 120, 130)  # Colour of the play cursor in the clip view

# --- The fixture and its variants -------------------------------------------------------------------------------


FILL = 2  # Note::fill of a note which only plays while FILL is held (FillMode::FILL)


def note_data(notes):
    """noteDataWithSplitProb: per note pos, length, velocity, lift, probability, iterance, fill. A note is (pos, length)
    or (pos, length, fill)."""
    return "0x" + "".join(
        "%08X%08X4040140000%02X" % (note[0], note[1], note[2] if len(note) > 2 else 0) for note in notes
    )


def note_row_tags(rows):
    return "".join(
        '\n\t\t\t\t<noteRow\n\t\t\t\t\ty="%d"%s\n\t\t\t\t\tnoteDataWithSplitProb="%s" />'
        % (key, "".join('\n\t\t\t\t\t%s="%s"' % item for item in attributes.items()), note_data(notes))
        for key, notes, attributes in rows
    )


def set_attributes(song, tag, values, after=0):
    """Set attributes of the first tag named tag from index after, where they are or added at its end."""
    start = song.index("<" + tag, after)
    end = song.index(">", start)
    closing = "/" if song[end - 1] == "/" else ""
    element = song[start : end - len(closing)].rstrip()
    for name, value in values.items():
        attribute = re.compile(r'(\s)%s="[^"]*"' % name)
        if attribute.search(element):
            element = attribute.sub(lambda m: '%s%s="%s"' % (m.group(1), name, value), element, count=1)
        else:
            element += ' %s="%s"' % (name, value)
    return song[:start] + element + (" /" if closing else "") + song[end:]


def fixture_song():
    with open(os.path.join(HERE, "fixture", "SONGS", "ARPTEST.XML")) as f:
        return f.read()


def make_song(
    card,
    name,
    rows,
    clip_direction=None,
    sync_level=None,
    sync_type=None,
    arp=None,
    params=None,
    clip_length=None,
    song_attributes=None,
    instances=None,
):
    """Write a variant of ARPTEST. rows: [(key, [(pos, length), ...], {extra noteRow attributes})]. arp: attributes of
    the clip's arpeggiator, params: of its soundParams (values as saved, e.g. with automation), song_attributes: of the
    song (e.g. its root note), instances: [(pos, length)] of the clip in the arrangement."""
    song = fixture_song()
    if song_attributes is not None:
        song = set_attributes(song, "song", song_attributes)
    if instances is not None:
        song = set_attributes(
            song, "sound", {"clipInstances": clip_instances_value(instances)}, song.index("<instruments>")
        )
    note_rows = note_row_tags(rows)
    song = re.sub(r"<noteRows>.*?</noteRows>", "<noteRows>" + note_rows + "\n\t\t\t</noteRows>", song, flags=re.S)
    clip_start = song.index("<instrumentClip")
    if clip_length is not None:
        song = set_attributes(song, "instrumentClip", {"length": clip_length})
    if clip_direction:
        at = song.index('\tlength="', clip_start) + 1
        song = song[:at] + 'sequenceDirection="%s"\n\t\t\t' % clip_direction + song[at:]
    arp_start = song.index("<arpeggiator", clip_start)
    arp_end = song.index("/>", arp_start)
    arp_tag = song[arp_start:arp_end]
    if sync_level is not None:
        arp_tag = re.sub(r'syncLevel="\d+"', 'syncLevel="%d"' % sync_level, arp_tag)
    if sync_type is not None:
        arp_tag = re.sub(r'syncType="\d+"', 'syncType="%d"' % sync_type, arp_tag)
    song = song[:arp_start] + arp_tag + song[arp_end:]
    if arp is not None:
        song = set_attributes(song, "arpeggiator", arp, clip_start)
    if params is not None:
        song = set_attributes(song, "soundParams", params, clip_start)
    write_song(card, name, song)


def clip_instances_value(instances):
    """clipInstances of an output as saved: pos, length and clip (the first session clip) per instance"""
    return "0x" + "".join("%08X%08X%08X" % (pos, length, 0) for pos, length in instances)


def make_midi_song(card, name, rows, arp=None):
    """Write a MIDI version of ARPTEST (channel 1), its arpeggiator set as the fixture's (up, 2 octaves, 16ths, same
    gate). arp: other attributes of the clip's arpeggiator."""
    song = fixture_song()
    instruments_start = song.index("<instruments>")
    song = (
        song[:instruments_start]
        + '<instruments>\n\t\t<midiChannel channel="0" suffix="-1" defaultVelocity="64" isArmedForRecording="0"'
        ' activeModFunction="0" colour="0" />\n\t</instruments>'
        + song[song.index("</instruments>") + len("</instruments>") :]
    )
    clip_start = song.index("<instrumentClip")
    clip_tag_end = song.index(">", clip_start)
    clip_tag = re.sub(r'\s+instrumentPreset(Name|Folder)="[^"]*"', "", song[clip_start:clip_tag_end])
    song = song[:clip_start] + clip_tag + ' midiChannel="0"' + song[clip_tag_end:]
    song = song[:clip_start] + re.sub(r"<soundParams.*?</soundParams>\s*", "", song[clip_start:], count=1, flags=re.S)
    # MIDI clips keep the arp gate in the arpeggiator, as a signed value
    values = {"gate": GATE - (1 << 32)}
    values.update(arp or {})
    song = set_attributes(song, "arpeggiator", values, clip_start)
    note_rows = note_row_tags(rows)
    song = re.sub(r"<noteRows>.*?</noteRows>", "<noteRows>" + note_rows + "\n\t\t\t</noteRows>", song, flags=re.S)
    write_song(card, name, song)


def write_song(card, name, song):
    with open(os.path.join(card, "SONGS", name + ".XML"), "w") as f:
        f.write(song)


def make_kit_song(card, name, rows, octaves=1, kit_arp=None, kit_params=None):
    """Write a kit version of ARPTEST: one drum per row (the fixture's synth sound), the kit arpeggiator set as the
    fixture's arp (up, 16ths, same gate) with the given octaves, and the clip set to affect the entire kit so that the
    arp menu is the kit's. rows: [([(pos, length), ...], {extra noteRow attributes}, {drum arpeggiator attributes})];
    the drum arpeggiator is off and in the kit arp unless given. kit_params: attributes of the clip's kitParams."""
    song = fixture_song()
    instruments_start = song.index("<instruments>")
    sound = song[song.index("<sound", instruments_start) : song.index("</sound>", instruments_start) + len("</sound>")]
    sound_body = sound[sound.index(">") + 1 :]
    drums = ""
    for i, (_, _, drum_arp) in enumerate(rows):
        arp = {"mode": "off", "arpMode": "off", "syncLevel": "6", "numOctaves": "1", "kitArp": "1"}
        arp.update(drum_arp)
        arp_tag = "<arpeggiator %s />" % " ".join('%s="%s"' % item for item in arp.items())
        body = re.sub(r"(<unison[^>]*/>)", lambda m: m.group(1) + "\n\t\t\t\t\t" + arp_tag, sound_body, count=1)
        drums += (
            '\n\t\t\t\t<sound name="D%d" polyphonic="poly" voicePriority="1" mode="subtractive" maxVoices="8">%s'
            % (i, body)
        )
    kit = (
        '<instruments>\n\t\t<kit presetName="KIT1" presetFolder="KITS" defaultVelocity="64" isArmedForRecording="0"'
        ' activeModFunction="0" colour="0" modFXType="none" lpfMode="24dB" hpfMode="HPLadder" filterRoute="H2L">'
        "\n\t\t\t<soundSources>%s\n\t\t\t</soundSources>\n\t\t\t<selectedDrumIndex>0</selectedDrumIndex>"
        "\n\t\t</kit>\n\t</instruments>" % drums
    )
    song = song[:instruments_start] + kit + song[song.index("</instruments>") + len("</instruments>") :]

    clip_start = song.index("<instrumentClip")
    song = set_attributes(
        song, "instrumentClip", {"instrumentPresetName": "KIT1", "instrumentPresetFolder": "KITS", "affectEntire": "1"}
    )
    arp = {"numOctaves": octaves}
    arp.update(kit_arp or {})
    song = set_attributes(song, "arpeggiator", arp, clip_start)
    # The kit's parameters: the song's (same set of unpatched parameters), with the fixture's arp gate
    song_params = re.search(r"<songParams(.*?)</songParams>", song, re.S).group(1)
    song_params = re.sub(r'arpeggiatorGate="[^"]*"', 'arpeggiatorGate="0x%08X"' % GATE, song_params)
    sound_params = re.search(r"<soundParams.*?</soundParams>", song[clip_start:], re.S).group(0)
    song = song[:clip_start] + re.sub(
        r"<soundParams.*?</soundParams>",
        lambda m: "<kitParams" + song_params + "</kitParams>",
        song[clip_start:],
        count=1,
        flags=re.S,
    )
    if kit_params is not None:
        song = set_attributes(song, "kitParams", kit_params, clip_start)
    note_rows = "".join(
        '\n\t\t\t\t<noteRow colourOffset="0"%s noteDataWithSplitProb="%s" drumIndex="%d">\n\t\t\t\t\t%s'
        "\n\t\t\t\t</noteRow>"
        % ("".join(' %s="%s"' % item for item in attributes.items()), note_data(notes), i, sound_params)
        for i, (notes, attributes, _) in enumerate(rows)
    )
    song = re.sub(
        r"<noteRows>.*?</noteRows>", lambda m: "<noteRows>" + note_rows + "\n\t\t\t</noteRows>", song, flags=re.S
    )
    write_song(card, name, song)


# --- Reading saved songs ----------------------------------------------------------------------------------------


def read_song(card, name):
    with open(os.path.join(card, "SONGS", name + ".XML")) as f:
        return f.read()


def attributes(tag):
    return dict(re.findall(r'(\w+)="([^"]*)"', tag))


def clip_attributes(song):
    start = song.index("<instrumentClip")
    return attributes(song[start : song.index(">", start)])


def clip_rows(song):
    """[{attributes}] of the instrument clip's note rows, bottom up."""
    return [attributes(tag) for tag in re.findall(r"<noteRow\b[^>]*>", song)]


def row_notes(row):
    """[{pos, length, velocity, probability, iterance, fill}] of a note row."""
    data = row.get("noteDataWithSplitProb", "0x")[2:]
    fields = (
        ("pos", 0, 8),
        ("length", 8, 16),
        ("velocity", 16, 18),
        ("probability", 20, 22),
        ("iterance", 22, 26),
        ("fill", 26, 28),
    )
    return [{name: int(data[i + a : i + b], 16) for name, a, b in fields} for i in range(0, len(data), 28)]


def clip_notes(song):
    """{key: [(pos, length), ...]}"""
    notes = {}
    for row in clip_rows(song):
        for note in row_notes(row):
            notes.setdefault(int(row["y"]), []).append((note["pos"], note["length"]))
    return notes


def layout_rows(song):
    """clip_rows() without empty note data, which isn't saved"""
    return [{k: v for k, v in row.items() if (k, v) != ("noteDataWithSplitProb", "0x")} for row in clip_rows(song)]


def kit_notes(song):
    """[[(pos, length), ...] per kit row, bottom up]"""
    return [[(note["pos"], note["length"]) for note in row_notes(row)] for row in clip_rows(song)]


def clip_arp(song):
    """{attributes} of the clip's arpeggiator"""
    clip = song.split("<instrumentClip", 1)[1]
    return attributes(re.search(r"<arpeggiator\b[^>]*>", clip).group(0))


def kit_drum_arps(song):
    """[{attributes} of each drum's arpeggiator], in the kit's order"""
    kit = song[song.index("<kit") : song.index("</kit>")]
    return [attributes(re.search(r"<arpeggiator\b[^>]*>", sound).group(0)) for sound in re.split(r"<sound\s", kit)[1:]]


def clip_param(song, name, tag="soundParams"):
    """A parameter of the clip's soundParams (or kitParams) as saved, decoded as (value, [(pos, interpolated,
    value), ...]). Older firmware saves it as name="0x<value>[<node value><pos>]...", firmware with layered
    parameters as name="1:<clip value>[<pos><offset from the clip value>]..." in a layeredPatchedParams or
    layeredUnpatchedParams tag under it, where a value is 8 hex digits, or w and 16 for a wide one."""
    clip = song.split("<instrumentClip", 1)[1]
    start = re.search(r"<%s\b" % tag, clip).start()
    end = clip.find("</%s>" % tag, start)
    block = clip[start : end if end != -1 else None]
    found = attributes(re.search(r"<%s\b[^>]*>" % tag, block).group(0))
    if name in found:
        return decode_legacy(found[name])
    for layered in re.findall(r"<layered(?:Patched|Unpatched)Params\b[^>]*>", block):
        values = attributes(layered)
        if name in values:
            return decode_layered(values[name])
    raise KeyError(name)


def to_signed(bits, width):
    return bits - (1 << width) if bits >= 1 << (width - 1) else bits


def decode_legacy(text):
    """(value, nodes) of a parameter saved as 0x<value>[<node value><pos>]..."""
    assert text.startswith("0x"), text
    digits = text[2:]
    value = to_signed(int(digits[:8], 16), 32)
    nodes = []
    for i in range(8, len(digits), 16):
        node_value = to_signed(int(digits[i : i + 8], 16), 32)
        pos = int(digits[i + 8 : i + 16], 16)
        nodes.append((pos & 0x7FFFFFFF, bool(pos >> 31), node_value))
    return value, nodes


def decode_layered(text):
    """(clip value, nodes with their absolute values) of a parameter saved as 1:<clip value>[<pos><offset>]..."""
    assert text.startswith("1:"), text
    rest = text[2:]

    def read_value(at):
        if rest[at] == "w":
            return to_signed(int(rest[at + 1 : at + 17], 16), 64), at + 17
        return to_signed(int(rest[at : at + 8], 16), 32), at + 8

    clip_value, at = read_value(0)
    nodes = []
    while at < len(rest):
        pos = int(rest[at : at + 8], 16)
        offset, at = read_value(at + 8)
        nodes.append((pos & 0x7FFFFFFF, bool(pos >> 31), clip_value + offset))
    return clip_value, nodes


def param_nodes(song, name, tag="soundParams"):
    """The automation nodes of a saved parameter, with absolute values"""
    return clip_param(song, name, tag)[1]


def fill_notes(song):
    """{key: [{note}, ...]} of the fill notes"""
    notes = {}
    for row in clip_rows(song):
        for note in row_notes(row):
            if note["fill"] == FILL:
                notes.setdefault(int(row["y"]), []).append(note)
    return notes


def fill_note(pos, length):
    """A fill note as note_data() writes it, as row_notes() reads it"""
    return {"pos": pos, "length": length, "velocity": 64, "probability": 20, "iterance": 0, "fill": FILL}


def notes_playing_without_fill(song):
    """clip_notes() without the fill notes"""
    notes = {}
    for row in clip_rows(song):
        for note in row_notes(row):
            if note["fill"] != FILL:
                notes.setdefault(int(row["y"]), []).append((note["pos"], note["length"]))
    return notes


def song_scale(song):
    """The song's root note and mode notes"""
    start = song.index("<song")
    return attributes(song[start : song.index(">", start)])["rootNote"], re.findall(r"<modeNote>(\d+)</modeNote>", song)


def arrangement_instances(song):
    """[(pos, length)] of the instances of the clip in the arrangement, from the output's clipInstances"""
    value = re.search(r'clipInstances="0x([0-9A-F]*)"', song).group(1)
    return [(int(value[i : i + 8], 16), int(value[i + 8 : i + 16], 16)) for i in range(0, len(value), 24)]


def clip_arp_mode(song):
    return re.search(r"<arpeggiator\s+mode=\"(\w+)\"", song.split("<instrumentClip", 1)[1]).group(1)


# --- What the arpeggiator should play --------------------------------------------------------------------------


def gate_ticks(period, gate=GATE):
    """Length of an arp note. The gate is checked once per tick, as it is 1/16 of a tick before the next tick, and the
    note ends at the first tick where the gate position has passed the gate threshold (so the end is rounded down).
    If it never does, the note lasts until the next one starts."""
    threshold = ((gate + 0x80000000) & 0xFFFFFFFF) >> 8
    return max(1, next((k for k in range(period) if ((16 * k + 15) << 20) // period >= threshold), period))


def full_chord_notes(period, length=BAR, gate=GATE, keys=(C, E, G, C + 12, E + 12, G + 12)):
    """C E G held all the time, up over 2 octaves: one note per period cycling C E G C' E' G'."""
    notes = {}
    for i, pos in enumerate(range(0, length, period)):
        notes.setdefault(keys[i % len(keys)], []).append((pos, min(gate_ticks(period, gate), length - pos)))
    return notes


def spread_velocity(velocity, spread):
    """Arpeggiator::calculateSpreadVelocity()"""
    if spread == 0:
        return velocity
    if spread < 0:
        diff = -((((-spread) << 24) * (velocity - 1)) >> 32 << 1)
    else:
        diff = ((spread << 24) * (127 - velocity)) >> 32 << 1
    return min(max(velocity + diff, 1), 127)


def sounding_windows(note, row_length, direction, render_length):
    """When a note of a row sounds while the clip plays: the row loops at its length, and on the passes it plays
    backwards a note sounds from its end to its start."""
    pos, length = note
    windows = []
    for i in range(render_length // row_length):
        reversed_pass = direction == "reverse" or (direction == "pingpong" and i % 2 == 1)
        start = i * row_length + (row_length - pos - length if reversed_pass else pos)
        windows.append((start, start + length))
    return windows


def starts(notes, keys):
    return sorted(pos for key in keys for pos, _ in notes.get(key, []))


# --- The emulated 7-segment display, to read popups ---------------------------------------------------------------

# SHIFT + LEARN + AFFECT ENTIRE switches the OLED to the 7-segment display drawn on it (OLED::renderEmulated7Seg()),
# when the Emulated Display community feature is set to Toggle. Its 4-character texts are easy to read back, unlike
# the OLED's fonts: popups are read this way.
COMMUNITY_FEATURES = """<?xml version="1.0" encoding="UTF-8"?>
<runtimeFeatureSettings>
\t<setting name="emulatedDisplay" value="1" />
</runtimeFeatureSettings>
"""
SEGMENT_LETTERS = bytes.fromhex("771F4E3D4F475E370438570E55151D6773055B0F3E275C493B6D")  # A to Z
SEGMENT_DIGITS = bytes.fromhex("7E306D79335B5F707F7B")  # 0 to 9
SEGMENT_CHARS = {0: " ", 0x01: "-", 0x08: "_"}
SEGMENT_CHARS.update({code: str(n) for n, code in enumerate(SEGMENT_DIGITS)})
SEGMENT_CHARS.update({code: chr(ord("A") + n) for n, code in enumerate(SEGMENT_LETTERS)})  # Letters over digits


def read_emulated_segments(dz):
    """The 4 characters of the emulated 7-segment display, from the 64 rows of the OLED's memory (its image starts 16
    rows down)."""
    rows = display.decode_oled(
        dz.q.qom_get(dz._dev("oled", "deluge-oled", "/machine/soc/oled"), "dz-framebuffer"), height=64
    )[16:]
    text = ""
    for i in range(4):
        x = 33 * i + 1
        code = 0
        for bit, y in ((6, 8), (0, 25), (3, 42)):
            code |= rows[y][x + 10] << bit
        for bit, dx, y in ((1, 1, 16), (2, 1, 33), (5, 19, 16), (4, 19, 33)):
            code |= rows[y][x + dx] << bit
        text += SEGMENT_CHARS.get(code, "?")
    return text


# --- Tests ------------------------------------------------------------------------------------------------------


class ArpFreezeTest(unittest.TestCase):
    def setUp(self):
        if not os.path.exists(FIRMWARE):
            self.skipTest("set ARP_FREEZE_FIRMWARE to a firmware with the arp freeze")
        if not os.path.exists(QEMU):
            self.skipTest("qemu-system-arm not built (scripts/build.sh) and DELUGEMU_QEMU_BIN not set")
        self.tmp = tempfile.mkdtemp(prefix="arpfreeze")
        # A folder ending in "_rw" gets the card's changes written back when the emulator quits
        self.card = os.path.join(self.tmp, "card_rw")
        shutil.copytree(os.path.join(HERE, "fixture"), self.card)
        os.makedirs(os.path.join(self.card, "SETTINGS"), exist_ok=True)
        with open(os.path.join(self.card, "SETTINGS", "CommunityFeatures.XML"), "w") as f:
            f.write(COMMUNITY_FEATURES)
        self.dz = None

    def tearDown(self):
        if self.dz is not None:
            self.dz.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def start(self, song):
        env = {"DELUGEMU_QEMU_BIN": QEMU}
        self.dz = DelugeSession.launch(
            firmware=FIRMWARE,
            sd=self.card,
            repo_root=REPO,
            int_log=os.path.join(self.tmp, "int.log"),
            boot_wait=15.0,
            env=env,
            audio="none",
        )
        # The first LOAD after boot is sometimes missed while the emulator is busy
        for attempt in range(3):
            try:
                self.dz.load_song(song)
                break
            except AssertionError:
                if attempt == 2:
                    raise
                self.dz.wait(3.0)
        self.dz.wait(1.5)

    def lit_pads(self):
        pads = self.dz.read_pads(flashes=False)
        return {(x, y) for x in range(16) for y in range(8) if max(pads[x][y]) > 0}

    def shift_pad(self, x, y):
        dz = self.dz
        dz.button(*SHIFT, True)
        dz.wait(0.3)
        dz.pad_event(x, y, True)
        dz.wait(0.3)
        dz.pad_event(x, y, False)
        dz.wait(0.2)
        dz.button(*SHIFT, False)
        dz.wait(0.8)

    arp_menu_pages = 4  # Basic, then 3 Pattern pages (2 for the kit arp, which has no chords)
    freeze_button = None  # Selects Freeze on its page if it's not alone there (SYNTH, KIT, MIDI, CV: columns 1-4)

    def use_kit_arp_menu(self):
        """The kit arp menu ends with Sequence Length then Freeze on its last page"""
        self.arp_menu_pages = 3
        self.freeze_button = Control.KIT

    def open_freeze_page(self):
        """Open the arp menu and go to its last page, where Freeze is alone"""
        self.shift_pad(*ARP_MODE_PAD)
        for _ in range(self.arp_menu_pages - 1):
            self.dz.press(Control.CROSS_SCREEN)
            self.dz.wait(0.6)
        return [tuple(row) for row in self.dz.read_oled()]

    def freeze(self, popup=None):
        """Freeze through the menu. With popup, check the popup it shows, on the 7-segment display."""
        if popup is not None:
            self.freeze_on_7seg(popup)
            return
        page = self.open_freeze_page()
        self.dz.press(Control.SELECT_ENC)  # Freeze: opens the confirmation
        self.dz.wait(0.8)
        self.assertNotEqual([tuple(row) for row in self.dz.read_oled()], page, "no confirmation shown")
        self.dz.press(Control.SELECT_ENC)  # OK
        self.dz.wait(1.5)
        self.dz.assert_no_aborts()

    def freeze_on_7seg(self, popup):
        """Freeze with the 7-segment display showing, switched to on the Freeze page of the arp menu (where the sound
        editor carries on), and back to the OLED afterwards"""
        self.assertIn(popup, self.freeze_showing_popups())

    def freeze_showing_popups(self):
        """freeze_on_7seg(), returning the popups shown"""
        dz = self.dz
        self.open_freeze_page()
        if self.freeze_button is not None:
            dz.press(self.freeze_button)  # Select Freeze among the items of the page
            dz.wait(0.6)
        self.swap_display()
        self.assertEqual(read_emulated_segments(dz), "FREZ")
        dz.press(Control.SELECT_ENC)  # Opens the confirmation
        dz.wait(0.8)
        dz.press(Control.SELECT_ENC)  # Sure
        # The popup blinks for a while: collect what's shown
        shown = set()
        for _ in range(30):
            shown.add(read_emulated_segments(dz).strip())
            dz.wait(0.05)
        dz.wait(1.5)
        self.swap_display()
        dz.assert_no_aborts()
        if "DONE" not in shown:
            # Refused before leaving the menu: still in it
            dz.press(Control.BACK)
            dz.wait(0.8)
        return shown

    def swap_display(self):
        """Between the OLED and the 7-segment display emulated on it"""
        dz = self.dz
        dz.button(*SHIFT, True)
        dz.wait(0.2)
        dz.button(*LEARN, True)
        dz.wait(0.2)
        dz.button(*AFFECT_ENTIRE, True)
        dz.wait(0.2)
        dz.button(*AFFECT_ENTIRE, False)
        dz.wait(0.2)
        dz.button(*LEARN, False)
        dz.button(*SHIFT, False)
        dz.wait(0.8)

    def undo(self, redo=False):
        dz = self.dz
        if redo:
            dz.button(*SHIFT, True)
            dz.wait(0.3)
        dz.button(*BACK, True)
        dz.wait(0.3)
        dz.button(*BACK, False)
        dz.wait(0.3)
        if redo:
            dz.button(*SHIFT, False)
        dz.wait(1.0)
        dz.assert_no_aborts()

    def save(self):
        """Save the song under the new name the Deluge suggests"""
        dz = self.dz
        dz.press(Control.SAVE)
        dz.wait(1.5)
        dz.press(Control.SELECT_ENC)
        dz.wait(1.5)
        dz.wait_sd_idle(quiet=1.5, timeout=30)

    def close(self):
        """Quit the emulator, which writes the card back"""
        self.dz.close()
        self.dz = None

    def freeze_and_save(self, song, popup=None):
        """Freeze the song and return the saved result."""
        self.start(song)
        self.freeze(popup)
        self.save()
        self.close()
        saved = read_song(self.card, song + " 2")
        self.assertEqual(clip_arp_mode(saved), "off")
        return saved

    def assert_refused(self, song, popup):
        """Freezing the song is refused with the popup, and leaves it as it was"""
        self.start(song)
        self.freeze(popup)
        self.save()
        self.close()
        original = read_song(self.card, song)
        saved = read_song(self.card, song + " 2")
        self.assertEqual(layout_rows(saved), layout_rows(original))
        for name in ("arpMode", "noteMode", "octaveMode", "numOctaves"):
            self.assertEqual(clip_arp(saved)[name], clip_arp(original)[name])
        for name in ("length", "sequenceDirection"):
            self.assertEqual(clip_attributes(saved).get(name), clip_attributes(original).get(name))
        return saved

    def assert_layout(self, saved, length):
        """The frozen clip plays forwards at the given length, its rows following it."""
        clip = clip_attributes(saved)
        self.assertEqual(int(clip["length"]), length)
        self.assertNotIn("sequenceDirection", clip)
        for row in clip_rows(saved):
            self.assertNotIn("length", row)
            self.assertNotIn("sequenceDirection", row)

    def assert_held_only_in(self, saved, windows, render_length):
        """E (and its octave) is arpeggiated only while it's held, and at least once in each long enough window."""
        notes = clip_notes(saved)
        e_starts = starts(notes, [E, E + 12])
        for pos in e_starts:
            self.assertTrue(any(s <= pos < e for s, e in windows), "E played at %d, outside %s" % (pos, windows))
        for s, e in windows:
            if e - s >= 6 * STEP:
                self.assertTrue(any(s <= pos < e for pos in e_starts), "E not played in %s" % ((s, e),))
        # C is held all the time: arpeggiated over the whole clip
        c_starts = starts(notes, [C, C + 12])
        self.assertLess(c_starts[0], 2 * STEP)
        self.assertGreaterEqual(c_starts[-1], render_length - 4 * STEP)
        self.assertEqual(starts(notes, list(notes)), list(range(0, render_length, STEP)), "not one note per 16th")

    # Timing

    def test_freeze_writes_the_arpeggiated_notes(self):
        saved = self.freeze_and_save("ARPTEST")
        self.assertEqual(clip_notes(saved), full_chord_notes(STEP))
        self.assert_layout(saved, BAR)

    def test_eighths(self):
        make_song(self.card, "ARP8TH", [(k, [(0, BAR)], {}) for k in (C, E, G)], sync_level=5)
        self.assertEqual(clip_notes(self.freeze_and_save("ARP8TH")), full_chord_notes(2 * STEP))

    def test_triplets(self):
        make_song(self.card, "ARPTRIP", [(k, [(0, BAR)], {}) for k in (C, E, G)], sync_type=SYNC_TYPE_TRIPLET)
        self.assertEqual(clip_notes(self.freeze_and_save("ARPTRIP")), full_chord_notes(STEP * 2 // 3))

    def test_dotted(self):
        make_song(self.card, "ARPDOT", [(k, [(0, BAR)], {}) for k in (C, E, G)], sync_type=SYNC_TYPE_DOTTED)
        self.assertEqual(clip_notes(self.freeze_and_save("ARPDOT")), full_chord_notes(STEP * 3 // 2))

    def test_unsynced(self):
        """Frozen at the current tempo: evenly spaced, up the chord."""
        make_song(self.card, "ARPFREE", [(k, [(0, BAR)], {}) for k in (C, E, G)], sync_level=0)
        notes = clip_notes(self.freeze_and_save("ARPFREE"))
        played = sorted((pos, key) for key, row in notes.items() for pos, _ in row)
        self.assertGreater(len(played), 3)
        gaps = [b[0] - a[0] for a, b in zip(played, played[1:])]
        self.assertLessEqual(max(gaps) - min(gaps), 1, "not evenly spaced: %s" % gaps)
        cycle = [C, E, G, C + 12, E + 12, G + 12]
        self.assertEqual([key for _, key in played], [cycle[i % 6] for i in range(len(played))])

    def test_drone_in_a_pingpong_clip(self):
        """Notes filling the whole clip keep sounding as the ping-pong clip turns, as when playing: the pattern carries
        on instead of starting again."""
        make_song(self.card, "ARPPPD", [(k, [(0, BAR)], {}) for k in (C, E, G)], clip_direction="pingpong")
        saved = self.freeze_and_save("ARPPPD")
        self.assert_layout(saved, 2 * BAR)
        self.assertEqual(clip_notes(saved), full_chord_notes(STEP, 2 * BAR))

    # Layouts: C held all the time, E held only part of the time

    def test_reverse_clip(self):
        e_note = (0, 8 * STEP)
        make_song(self.card, "ARPREV", [(C, [(0, BAR)], {}), (E, [e_note], {})], clip_direction="reverse")
        saved = self.freeze_and_save("ARPREV")
        self.assert_layout(saved, BAR)
        self.assert_held_only_in(saved, sounding_windows(e_note, BAR, "reverse", BAR), BAR)

    def test_pingpong_clip(self):
        e_note = (0, 8 * STEP)
        make_song(self.card, "ARPPP", [(C, [(0, BAR)], {}), (E, [e_note], {})], clip_direction="pingpong")
        saved = self.freeze_and_save("ARPPP")
        self.assert_layout(saved, 2 * BAR)
        self.assert_held_only_in(saved, sounding_windows(e_note, BAR, "pingpong", 2 * BAR), 2 * BAR)

    def test_row_with_its_own_length(self):
        e_note = (0, 6 * STEP)
        row_length = 12 * STEP
        make_song(self.card, "ARPRLEN", [(C, [(0, BAR)], {}), (E, [e_note], {"length": row_length})])
        saved = self.freeze_and_save("ARPRLEN")
        render_length = math.lcm(BAR, row_length)  # 3 bars
        self.assert_layout(saved, render_length)
        self.assert_held_only_in(saved, sounding_windows(e_note, row_length, "forward", render_length), render_length)

    def test_row_with_its_own_direction(self):
        e_note = (0, 6 * STEP)
        make_song(self.card, "ARPRDIR", [(C, [(0, BAR)], {}), (E, [e_note], {"sequenceDirection": "reverse"})])
        saved = self.freeze_and_save("ARPRDIR")
        self.assert_layout(saved, BAR)
        self.assert_held_only_in(saved, sounding_windows(e_note, BAR, "reverse", BAR), BAR)

    def test_pingpong_row_with_its_own_length_in_a_reversed_clip(self):
        e_note = (2 * STEP, 6 * STEP)
        row_length = 12 * STEP
        make_song(
            self.card,
            "ARPMIX",
            [(C, [(0, BAR)], {}), (E, [e_note], {"length": row_length, "sequenceDirection": "pingpong"})],
            clip_direction="reverse",
        )
        saved = self.freeze_and_save("ARPMIX")
        render_length = math.lcm(BAR, 2 * row_length)  # 3 bars
        self.assert_layout(saved, render_length)
        self.assert_held_only_in(saved, sounding_windows(e_note, row_length, "pingpong", render_length), render_length)

    # Undo

    def test_undo_restores_notes_and_arp(self):
        self.start("ARPTEST")
        before = self.lit_pads()
        freeze_page_with_arp_on = self.open_freeze_page()
        self.dz.press(Control.BACK)  # Out of the menu
        self.dz.wait(0.8)

        self.freeze()
        self.assertNotEqual(self.lit_pads(), before)
        # The arp is off now: the Freeze slot shows a dash instead of "Apply"
        self.assertNotEqual(self.open_freeze_page(), freeze_page_with_arp_on)
        self.dz.press(Control.BACK)
        self.dz.wait(0.8)

        self.dz.press(Control.BACK)  # Undo
        self.dz.wait(1.0)
        self.dz.assert_no_aborts()
        self.assertEqual(self.lit_pads(), before)
        self.assertEqual(self.open_freeze_page(), freeze_page_with_arp_on)

    def test_undo_after_rows_made_below(self):
        """C and E held, the arp over 2 octaves: C' and E' get new rows, below 4 muted rows (which don't go to the arp).
        Each new row is made in the lower half of the rows, which moves the rows below it in memory. Undo brings back
        the song as it was, without frozen notes left on any of the new rows."""
        muted = [(k, [(0, STEP)], {"muted": 1}) for k in (G + 12, G + 14, G + 16, C + 24)]
        make_song(self.card, "ARPBELOW", [(k, [(0, BAR)], {}) for k in (C, E)] + muted)
        self.start("ARPBELOW")
        self.freeze("DONE")
        self.save()
        self.undo()
        self.save()
        self.close()
        original = read_song(self.card, "ARPBELOW")
        frozen = read_song(self.card, "ARPBELOW 2")
        undone = read_song(self.card, "ARPBELOW 3")
        self.assertEqual(sorted(clip_notes(frozen)), [C, E, C + 12, E + 12, G + 12, G + 14, G + 16, C + 24])
        self.assertEqual(clip_notes(undone), clip_notes(original))
        # Undo leaves the new rows empty, as for any note added on a new row
        self.assertEqual([row for row in layout_rows(undone) if list(row) != ["y"]], layout_rows(original))
        for name in ("arpMode", "noteMode", "octaveMode", "numOctaves"):
            self.assertEqual(clip_arp(undone)[name], clip_arp(original)[name])

    # Refusals and what's left as it was

    def test_muted_row_in_the_way_is_refused(self):
        """The second octave of C lands on a muted row: refused, as the note would be silent there"""
        make_song(self.card, "ARPMUTE", [(C, [(0, BAR)], {}), (C + 12, [], {"muted": 1})])
        self.assert_refused("ARPMUTE", "ROW")

    def test_automation_in_a_pingpong_clip_is_refused(self):
        """Unrolling a ping-pong clip would have to write out its automation too, which isn't done"""
        automation = "0x100000004000000000000000C0000000000000C0"
        make_song(
            self.card,
            "ARPAUTO",
            [(k, [(0, BAR)], {}) for k in (C, E, G)],
            clip_direction="pingpong",
            params={"lpfFrequency": automation},
        )
        saved = self.assert_refused("ARPAUTO", "AUTO")
        self.assertEqual(param_nodes(saved, "lpfFrequency"), decode_legacy(automation)[1])
        self.assertEqual(clip_attributes(saved)["sequenceDirection"], "pingpong")

    def test_automation_is_kept_when_the_layout_stays(self):
        """A forward clip keeps its length: it's frozen, and its automation is left as it is"""
        automation = "0x100000004000000000000000C0000000000000C0"
        make_song(self.card, "ARPAUTOK", [(k, [(0, BAR)], {}) for k in (C, E, G)], params={"lpfFrequency": automation})
        saved = self.freeze_and_save("ARPAUTOK", "DONE")
        self.assertEqual(clip_notes(saved), full_chord_notes(STEP))
        self.assert_layout(saved, BAR)
        self.assertEqual(param_nodes(saved, "lpfFrequency"), decode_legacy(automation)[1])

    # Kits: the kit arpeggiator plays rows, its keys are row indexes (an octave up is 12 rows up)

    KIT_ROWS = [
        ([(0, BAR)], {}, {}),  # Held all the time
        ([(0, 4 * STEP)], {"length": 8 * STEP}, {"mode": "up", "arpMode": "arp"}),  # Own length, own arp on
        ([(0, 4 * STEP)], {"sequenceDirection": "reverse"}, {}),  # Plays backwards: sounds at the end of the bar
        ([(2 * STEP, STEP)], {}, {"kitArp": "0"}),  # Not in the kit arp
    ]

    def test_kit(self):
        """The kit arp's notes land on the rows it plays; rows with their own length or direction are written out as
        they sound; a row not in the kit arp and the rows' own arps are left as they are"""
        self.use_kit_arp_menu()
        make_kit_song(self.card, "ARPKIT", self.KIT_ROWS)
        saved = self.freeze_and_save("ARPKIT", "DONE")
        self.assert_layout(saved, BAR)
        rows = kit_notes(saved)
        self.assertEqual(len(rows), 4)
        windows = {
            0: [(0, BAR)],
            1: sounding_windows((0, 4 * STEP), 8 * STEP, "forward", BAR),
            2: sounding_windows((0, 4 * STEP), BAR, "reverse", BAR),
        }
        played = sorted((pos, row) for row in windows for pos, _ in rows[row])
        self.assertEqual([pos for pos, _ in played], list(range(0, BAR, STEP)), "not one note per 16th")
        for pos, row in played:
            self.assertTrue(any(s <= pos < e for s, e in windows[row]), "row %d played at %d" % (row, pos))
        for row in (1, 2):
            for s, e in windows[row]:
                self.assertTrue(any(s <= pos < e for pos, _ in rows[row]), "row %d not played in %s" % (row, (s, e)))
        for row in windows:
            for pos, length in rows[row]:
                self.assertEqual(length, gate_ticks(STEP), "row %d at %d" % (row, pos))
        self.assertEqual(rows[3], [(2 * STEP, STEP)])
        self.assertEqual([arp["arpMode"] for arp in kit_drum_arps(saved)], ["off", "arp", "off", "off"])
        self.assertEqual([arp["kitArp"] for arp in kit_drum_arps(saved)], ["1", "1", "1", "0"])

    def test_kit_undo(self):
        """Undo brings back the kit's notes, row layouts and kit arp"""
        self.use_kit_arp_menu()
        make_kit_song(self.card, "ARPKITU", self.KIT_ROWS)
        self.start("ARPKITU")
        self.freeze("DONE")
        self.undo()
        self.save()
        self.close()
        original = read_song(self.card, "ARPKITU")
        saved = read_song(self.card, "ARPKITU 2")
        self.assertEqual(layout_rows(saved), layout_rows(original))
        self.assertEqual(clip_arp(saved)["arpMode"], "arp")
        self.assertEqual(clip_attributes(saved)["length"], str(BAR))
        self.assertEqual([arp["arpMode"] for arp in kit_drum_arps(saved)], ["off", "arp", "off", "off"])

    def kit_reaching_row_12(self, row_12):
        """Row 0 held, kit arp over 2 octaves: it plays rows 0 and 12"""
        rows = [([(0, BAR)], {}, {})] + [([], {}, {})] * 11
        rows.append(row_12)
        return rows

    def test_kit_arp_playing_a_row_not_in_the_kit_arp_is_refused(self):
        self.use_kit_arp_menu()
        make_kit_song(self.card, "ARPKITX", self.kit_reaching_row_12(([], {}, {"kitArp": "0"})), octaves=2)
        self.assert_refused("ARPKITX", "ROW")

    def test_kit_arp_playing_a_muted_row_is_refused(self):
        self.use_kit_arp_menu()
        make_kit_song(self.card, "ARPKITM", self.kit_reaching_row_12(([], {"muted": 1}, {})), octaves=2)
        self.assert_refused("ARPKITM", "ROW")

    def test_kit_with_nothing_going_to_the_kit_arp_is_refused(self):
        """No row is in the kit arp: there's nothing to freeze, and the kit arp stays on"""
        self.use_kit_arp_menu()
        rows = [([(0, BAR)], {}, {"kitArp": "0"}), ([(2 * STEP, STEP)], {}, {"kitArp": "0"})]
        make_kit_song(self.card, "ARPKITN", rows)
        saved = self.assert_refused("ARPKITN", "NONE")
        self.assertEqual(kit_notes(saved), [[(0, BAR)], [(2 * STEP, STEP)]])
        self.assertEqual(clip_arp(saved)["arpMode"], "arp")

    # Notes the arp gets

    def test_fill_notes_are_left_out(self):
        """E only plays while FILL is held: the arp plays C and G only. The fill note is kept as it is, as it only
        plays while FILL is held (not frozen: with the arp on it would go through the arp)."""
        make_song(self.card, "ARPFILL", [(C, [(0, BAR)], {}), (E, [(0, BAR, FILL)], {}), (G, [(0, BAR)], {})])
        saved = self.freeze_and_save("ARPFILL", "DONE")
        self.assertEqual(notes_playing_without_fill(saved), full_chord_notes(STEP, keys=(C, G, C + 12, G + 12)))
        self.assertEqual(fill_notes(saved), {E: [fill_note(0, BAR)]})
        for row in clip_rows(saved):
            for note in row_notes(row):
                self.assertEqual(note["probability"], 20)  # Always plays

    def test_fill_notes_are_kept_on_frozen_rows(self):
        """Fill notes on a row with notes going to the arp (C, released on the last tick for a fill note) and on a row
        the arp plays (C') are kept as they are, beside the frozen notes"""
        make_song(
            self.card,
            "ARPFILLK",
            [
                (C, [(0, BAR - 1), (BAR - 1, 1, FILL)], {}),
                (E, [(0, BAR)], {}),
                (G, [(0, BAR)], {}),
                (C + 12, [(4 * STEP, 4 * STEP, FILL)], {}),
            ],
        )
        saved = self.freeze_and_save("ARPFILLK", "DONE")
        self.assertEqual(notes_playing_without_fill(saved), full_chord_notes(STEP))
        self.assertEqual(fill_notes(saved), {C: [fill_note(BAR - 1, 1)], C + 12: [fill_note(4 * STEP, 4 * STEP)]})
        self.assert_layout(saved, BAR)

    def test_note_outside_the_scale_becomes_an_accidental(self):
        """In C# major, C#9 (121) held with the arp over 2 octaves: the arp plays its second octave as G9 (127), the
        highest note, which is outside the scale and has no row. It's frozen as an accidental: the song's scale doesn't
        change, and the empty muted row of the clip stays."""
        rows = [(104, [], {"muted": 1}), (121, [(0, BAR)], {})]
        make_song(self.card, "ARPSCALE", rows, song_attributes={"rootNote": 1})
        original = read_song(self.card, "ARPSCALE")
        saved = self.freeze_and_save("ARPSCALE", "DONE")
        notes = {121: [], 127: []}
        for i, pos in enumerate(range(0, BAR, STEP)):
            notes[121 if i % 2 == 0 else 127].append((pos, gate_ticks(STEP)))
        self.assertEqual(clip_notes(saved), notes)
        self.assertEqual([int(row["y"]) for row in clip_rows(saved)], [104, 121, 127])
        self.assertEqual(song_scale(saved), song_scale(original))

    def test_chord_notes_above_127_are_left_out_for_synths(self):
        """G9 (127) held, with chords on every step: the arp keeps the note it chords on within 0-127, not the notes
        added above it. A synth plays them, but rows only go up to 127: they're left out."""
        chords = {"chordProbability": "0x7FFFFFFF", "chordPolyphony": "0x7FFFFFFF"}
        make_song(self.card, "ARPHIGH", [(127, [(0, BAR)], {})], arp={"numOctaves": 1}, params=chords)
        saved = self.freeze_and_save("ARPHIGH", "DONE")
        self.assertEqual(clip_notes(saved), {127: [(pos, gate_ticks(STEP)) for pos in range(0, BAR, STEP)]})
        self.assertEqual([int(row["y"]) for row in clip_rows(saved)], [127])

    def test_chord_notes_above_127_are_left_out_for_midi(self):
        """As above for a MIDI clip"""
        arp = {"numOctaves": 1, "chordProbability": -1, "chordPolyphony": -1}
        make_midi_song(self.card, "ARPHIGHM", [(127, [(0, BAR)], {})], arp=arp)
        saved = self.freeze_and_save("ARPHIGHM", "DONE")
        self.assertEqual(clip_notes(saved), {127: [(pos, gate_ticks(STEP)) for pos in range(0, BAR, STEP)]})
        self.assertEqual([int(row["y"]) for row in clip_rows(saved)], [127])

    def test_fill_note_in_the_way_is_refused(self):
        """The arp plays C' at the 4th 16th, where a fill note is"""
        make_song(
            self.card,
            "ARPFILLX",
            [(k, [(0, BAR)], {}) for k in (C, E, G)] + [(C + 12, [(3 * STEP, 2 * STEP, FILL)], {})],
        )
        self.assert_refused("ARPFILLX", "FILL")

    def test_fill_notes_on_a_row_written_out_are_refused(self):
        """E has its own length, so it's written out over 3 bars: its fill note would have to be too"""
        make_song(
            self.card,
            "ARPFILLL",
            [(C, [(0, BAR)], {}), (E, [(0, 6 * STEP), (8 * STEP, 2 * STEP, FILL)], {"length": 12 * STEP})],
        )
        self.assert_refused("ARPFILLL", "FILL")

    def test_empty_kit_row_is_left_as_it_is(self):
        """An empty row with its own length and direction doesn't take part: the clip isn't written out over 5 bars
        (which its automation would refuse), and the row keeps its length and direction"""
        self.use_kit_arp_menu()
        automation = "0x100000004000000000000000C0000000000000C0"
        make_kit_song(
            self.card,
            "ARPKITE",
            [([(0, BAR)], {}, {}), ([], {"length": 5 * STEP, "sequenceDirection": "reverse"}, {})],
            kit_params={"modFXDepth": automation},
        )
        saved = self.freeze_and_save("ARPKITE", "DONE")
        self.assertEqual(clip_attributes(saved)["length"], str(BAR))
        self.assertNotIn("sequenceDirection", clip_attributes(saved))
        rows = clip_rows(saved)
        self.assertEqual(len(rows), 2)
        self.assertEqual(kit_notes(saved)[0], [(pos, gate_ticks(STEP)) for pos in range(0, BAR, STEP)])
        self.assertEqual(kit_notes(saved)[1], [])
        self.assertEqual((rows[1].get("length"), rows[1].get("sequenceDirection")), (str(5 * STEP), "reverse"))
        self.assertNotIn("length", rows[0])
        self.assertEqual(param_nodes(saved, "modFXDepth", "kitParams"), decode_legacy(automation)[1])

    def test_as_played_chords(self):
        """Chords of 6 notes, played again every 4 16ths: the notes of a chord start together, and go to the arp from
        the bottom row up, as when playing. In "as played" mode it plays the first 4 of them in that order, each
        time, also when frozen again."""
        keys = (C, C + 2, E, E + 1, G, G + 2)
        chords = [(pos, 4 * STEP) for pos in range(0, BAR, 4 * STEP)]
        make_song(
            self.card, "ARPPLAYED", [(k, chords, {}) for k in keys], arp={"noteMode": "asPlayed", "numOctaves": 1}
        )
        self.start("ARPPLAYED")
        self.freeze("DONE")
        self.save()
        self.undo()
        self.freeze("DONE")
        self.save()
        self.close()
        expected = {keys[i]: [(pos + i * STEP, gate_ticks(STEP)) for pos, _ in chords] for i in range(4)}
        self.assertEqual(clip_notes(read_song(self.card, "ARPPLAYED 2")), expected)
        self.assertEqual(clip_notes(read_song(self.card, "ARPPLAYED 3")), expected)

    # Gate and glide

    def test_gate_below_100_leaves_a_gap(self):
        gate = 0x73333333  # 95 %
        chord = [(k, [(0, BAR)], {}) for k in (C, E, G)]
        make_song(self.card, "ARPG95", chord, params={"arpeggiatorGate": "0x%08X" % gate})
        notes = clip_notes(self.freeze_and_save("ARPG95"))
        self.assertEqual(gate_ticks(STEP, gate), STEP - 2)  # 22.8 ticks, rounded down
        self.assertEqual(notes, full_chord_notes(STEP, gate=gate))

    def test_full_gate_is_legato(self):
        gate = 0x7FFFFFFF
        chord = [(k, [(0, BAR)], {}) for k in (C, E, G)]
        make_song(self.card, "ARPG100", chord, params={"arpeggiatorGate": "0x%08X" % gate})
        notes = clip_notes(self.freeze_and_save("ARPG100"))
        self.assertEqual(notes, full_chord_notes(STEP, gate=gate))
        self.assertEqual({length for row in notes.values() for _, length in row}, {STEP})

    def test_glide(self):
        """Gliding is played when notes overlap: each note lasts until a tick after the next one starts (the last
        one ends with the clip)"""
        chord = [(k, [(0, BAR)], {}) for k in (C, E, G)]
        make_song(self.card, "ARPGLIDE", chord, params={"glideProbability": "0x7FFFFFFF"})
        notes = clip_notes(self.freeze_and_save("ARPGLIDE"))
        played = sorted((pos, length) for row in notes.values() for pos, length in row)
        self.assertEqual([pos for pos, _ in played], list(range(0, BAR, STEP)))
        self.assertEqual([length for _, length in played], [STEP + 1] * 15 + [STEP])

    # Randomizer

    def test_unsynced_locked_randomizer_restarts_each_pass(self):
        """With the randomizer locked, the velocity spread follows the saved sequence of 16 values, which starts again
        where the clip does (also where a ping-pong clip turns). The notes carry on across the turn.

        When the clip starts, the notes start before the arp is ticked (as in Session::doTickForward()): unsynced, the
        arp plays the first note right away, then starts the sequence again at the tick, so the first value is used
        twice. Where the clip turns the notes are held through, so the sequence just starts again."""
        spreads = [0, 64, -64, 127, -127, 32, -32, 16, -16, 96, -96, 48, -48, 80, -80, 8]
        make_song(
            self.card,
            "ARPRND",
            [(k, [(0, BAR)], {}) for k in (C, E, G)],
            clip_direction="pingpong",
            sync_level=0,
            arp={
                "randomizerLock": 1,
                "lastLockedVelocitySpread": -0x80000000,  # As the parameter below is: the saved values apply
                "lockedVelocitySpreadArray": "".join("%02X" % (v & 0xFF) for v in spreads),
            },
            params={"spreadVelocity": "0x00000000"},
        )
        saved = self.freeze_and_save("ARPRND", "DONE")
        self.assert_layout(saved, 2 * BAR)
        played = sorted(
            (note["pos"], note["velocity"], int(row["y"])) for row in clip_rows(saved) for note in row_notes(row)
        )
        passes = [[n for n in played if n[0] < BAR], [n for n in played if n[0] >= BAR]]
        # Without starting again, the second pass would carry on from where the first one got to
        self.assertNotEqual((len(passes[0]) - 1) % 16, 0, "can't tell the sequence starting again from it wrapping")
        sequence = [spread_velocity(64, spreads[i % 16]) for i in range(32)]
        self.assertEqual([v for _, v, _ in passes[0]], (sequence[:1] + sequence)[: len(passes[0])])
        self.assertEqual([v for _, v, _ in passes[1]], sequence[: len(passes[1])])
        cycle = [C, E, G, C + 12, E + 12, G + 12]
        self.assertEqual([key for _, _, key in played], [cycle[i % 6] for i in range(len(played))])
        # Not randomized again with the arp off
        self.assertEqual(clip_param(saved, "spreadVelocity"), (-(1 << 31), []))

    def test_automated_note_probability_is_refused(self):
        """The automation would keep randomizing the frozen notes: refused, and left as it is"""
        automation = "0x100000004000000000000000C0000000000000C0"
        make_song(
            self.card, "ARPPROB", [(k, [(0, BAR)], {}) for k in (C, E, G)], params={"noteProbability": automation}
        )
        saved = self.assert_refused("ARPPROB", "AUTO")
        self.assertEqual(param_nodes(saved, "noteProbability"), decode_legacy(automation)[1])
        self.assertEqual(clip_notes(saved), {k: [(0, BAR)] for k in (C, E, G)})

    # Undo and redo

    def test_redo_after_undo(self):
        """Redo brings back the same notes and layout as the freeze, for a ping-pong clip with a row of its own
        length (written out over 6 bars)"""
        e_note = (2 * STEP, 6 * STEP)
        row_length = 12 * STEP
        make_song(
            self.card,
            "ARPREDO",
            [(C, [(0, BAR)], {}), (E, [e_note], {"length": row_length})],
            clip_direction="pingpong",
        )
        self.start("ARPREDO")
        self.freeze("DONE")
        self.save()
        self.undo()
        self.undo(redo=True)
        self.save()
        self.close()
        frozen = read_song(self.card, "ARPREDO 2")
        redone = read_song(self.card, "ARPREDO 3")
        render_length = math.lcm(2 * BAR, row_length)
        self.assert_layout(frozen, render_length)
        self.assert_held_only_in(frozen, sounding_windows(e_note, row_length, "pingpong", render_length), render_length)
        self.assertEqual(clip_rows(redone), clip_rows(frozen))
        self.assertEqual(clip_attributes(redone)["length"], str(render_length))
        self.assertEqual(clip_arp_mode(redone), "off")

    # Arrangement

    def test_arrangement_instances_keep_their_length(self):
        """A ping-pong clip in the arrangement, once where it's as long as the clip and has room to get longer, then
        at the end. Frozen, the clip is twice as long and plays its first bar as before: the instances keep their
        lengths, also through undo and redo."""
        e_note = (0, 8 * STEP)
        instances = [(0, BAR), (BAR + BAR // 2, BAR)]
        make_song(
            self.card,
            "ARPARR",
            [(C, [(0, BAR)], {}), (E, [e_note], {})],
            clip_direction="pingpong",
            instances=instances,
        )
        self.start("ARPARR")
        self.freeze("DONE")
        self.save()
        self.undo()
        self.save()
        self.undo(redo=True)
        self.save()
        self.close()
        original = read_song(self.card, "ARPARR")
        frozen, undone, redone = (read_song(self.card, "ARPARR %d" % n) for n in (2, 3, 4))
        self.assertEqual(arrangement_instances(original), instances)
        self.assert_layout(frozen, 2 * BAR)
        self.assertEqual(arrangement_instances(frozen), instances)
        self.assertEqual(arrangement_instances(undone), instances)
        self.assertEqual(clip_notes(undone), clip_notes(original))
        self.assertEqual(clip_attributes(undone)["length"], str(BAR))
        self.assertEqual(clip_attributes(undone)["sequenceDirection"], "pingpong")
        self.assertEqual(arrangement_instances(redone), instances)
        self.assertEqual(clip_rows(redone), clip_rows(frozen))

    # Playback

    def launch_pad(self, x=16, y=7):
        """The clip's launch pad in song view (the clip is on the top row) over 3 s: G lit, . off"""
        states = ""
        for _ in range(30):
            states += "G" if max(self.dz.read_pads(flashes=False)[x][y]) > 0 else "."
            self.dz.wait(0.1)
        return states

    def test_armed_clip_stays_armed(self):
        """Freezing while playing, with the clip armed to stop, keeps it armed (its launch pad blinks), also through
        undo and redo; and the notes are frozen as when stopped. The clip is 32 bars long so that it doesn't reach its
        end, where it would stop, during the test."""
        length = 32 * BAR
        make_song(self.card, "ARPARM", [(k, [(0, length)], {}) for k in (C, E, G)], clip_length=length)
        self.start("ARPARM")
        dz = self.dz
        dz.press(Control.PLAY)
        dz.wait(1.0)
        dz.press(Control.SESSION_VIEW)
        dz.wait(1.0)
        self.assertEqual(self.launch_pad(), "G" * 30, "not playing")
        dz.pad(16, 7)  # Arm to stop
        dz.wait(0.5)
        blinking = re.compile(r"G+\.+G")
        self.assertRegex(self.launch_pad(), blinking, "not armed")
        dz.press(Control.CLIP_VIEW)
        dz.wait(1.0)
        self.freeze()
        dz.press(Control.SESSION_VIEW)
        dz.wait(1.0)
        self.assertRegex(self.launch_pad(), blinking, "not armed after freezing")
        self.undo()
        dz.press(Control.SESSION_VIEW)
        dz.wait(1.0)
        self.assertRegex(self.launch_pad(), blinking, "not armed after undo")
        self.undo(redo=True)
        dz.press(Control.SESSION_VIEW)
        dz.wait(1.0)
        self.assertRegex(self.launch_pad(), blinking, "not armed after redo")
        self.save()
        self.close()
        saved = read_song(self.card, "ARPARM 2")
        self.assertEqual(clip_arp_mode(saved), "off")
        self.assertEqual(clip_notes(saved), full_chord_notes(STEP, length))

    def cursor_column(self):
        """The column of the play cursor in the clip view: the pads drawn in the cursor's colour"""
        pads = self.dz.read_pads(flashes=False)
        columns = [x for x in range(16) if sum(tuple(pads[x][y]) == CURSOR for y in range(8)) >= 4]
        return columns[0] if len(columns) == 1 else None

    def test_undo_where_a_pingpong_clip_turns(self):
        """Undoing a freeze while playing, just as the ping-pong clip turns to play backwards, keeps it in the pass it's
        in: redoing then puts the frozen clip where it was. The clip is 3 ticks long and plays at 2.5 s per tick, so
        that the undo is done within the tick where it turns, and the play cursor (one tick per column) shows the
        place of the frozen clip."""
        tick = 2.5
        make_song(
            self.card,
            "ARPTURN",
            [(k, [(0, 3)], {}) for k in (C, E, G)],
            clip_direction="pingpong",
            clip_length=3,
            song_attributes={"xZoom": 1, "timePerTimerTick": int(44100 * tick)},
        )
        self.start("ARPTURN")
        dz = self.dz
        self.freeze()  # Stopped: the clip is now 6 ticks long, playing forwards
        dz.press(Control.PLAY)
        # Undo at tick 3, where the ping-pong clip would turn: it plays the start of its second pass, backwards
        self.assertTrue(dz.wait_until(lambda _: self.cursor_column() == 3, timeout=6 * tick, poll=0.05), "not playing")
        at_tick_3 = time.monotonic()
        self.undo()
        self.undo(redo=True)
        column = self.cursor_column()
        elapsed_ticks = 3 + int((time.monotonic() - at_tick_3) / tick)
        self.assertIsNotNone(column)
        # Within a tick of where the clip has got to (a pass off would be 3 columns off)
        self.assertIn(
            (column - elapsed_ticks) % 6, (0, 1, 5), "frozen clip at %d after %d ticks" % (column, elapsed_ticks)
        )
        self.save()
        self.close()
        self.assertEqual(clip_attributes(read_song(self.card, "ARPTURN 2"))["length"], "6")

    # Working animation

    def freeze_watching_oled(self, seconds=4.0):
        """Freeze through the menu, returning the OLED frames from confirming on, for the given time"""
        dz = self.dz
        self.open_freeze_page()
        dz.press(Control.SELECT_ENC)  # Opens the confirmation
        dz.wait(0.8)
        dz.hold(Control.SELECT_ENC)  # OK, as press() does, without waiting while it's held
        start = time.monotonic()
        frames = []
        released = False
        while time.monotonic() - start < seconds:
            if not released and time.monotonic() - start >= 0.1:
                dz.release()
                released = True
            frames.append(dz.read_oled())
        dz.assert_no_aborts()
        return frames

    def assert_working_animation_shown_then_removed(self, frames):
        shown = [shows_working_animation(frame) for frame in frames]
        self.assertTrue(any(shown), "working animation not shown")
        first = shown.index(True)
        self.assertFalse(any(shown[first + shown[first:].index(False) :]), "working animation shown again")
        self.assertFalse(shown[-1], "working animation not removed")

    def test_long_freeze_shows_the_working_animation(self):
        """A freeze taking a while (1000 bars, 16000 notes) shows the working animation, removed once it's done"""
        length = 1000 * BAR
        make_song(self.card, "ARPLONG", [(k, [(0, length)], {}) for k in (C, E, G)], clip_length=length)
        self.start("ARPLONG")
        self.assert_working_animation_shown_then_removed(self.freeze_watching_oled())
        self.save()
        self.close()
        saved = read_song(self.card, "ARPLONG 2")
        self.assertEqual(clip_arp_mode(saved), "off")
        self.assertEqual(sum(len(row) for row in clip_notes(saved).values()), length // STEP)

    def test_long_refused_freeze_removes_the_working_animation(self):
        """Refused after taking a while (1100 bars, more than 16384 notes), the working animation is removed too, and
        the menu stays open"""
        length = 1100 * BAR
        make_song(self.card, "ARPFULL", [(k, [(0, length)], {}) for k in (C, E, G)], clip_length=length)
        self.start("ARPFULL")
        self.assert_working_animation_shown_then_removed(self.freeze_watching_oled())
        self.dz.press(Control.BACK)  # Out of the menu
        self.dz.wait(0.8)
        self.save()
        self.close()
        self.assertNotEqual(clip_arp_mode(read_song(self.card, "ARPFULL 2")), "off")


def shows_working_animation(frame):
    """Whether the OLED frame shows the working animation in its top right corner: two boxes, 6 pixels wide with 4
    between them, on its top and bottom edges"""
    edge = [True] * 6 + [False] * 4 + [True] * 6
    return all([bool(frame[y][x]) for x in range(112, 128)] == edge for y in (23, 30))


if __name__ == "__main__":
    unittest.main()
