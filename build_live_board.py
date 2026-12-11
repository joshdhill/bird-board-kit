"""Build the live daily board from BirdNET-Go's database.

BirdNET-Go logs every detection into birdnet.db (SQLite) on the PC.
This script reads today's detections out of that database and rebuilds
board-live.html: the same pictures-only poster as the demo, but with
real species, counts, and first/last heard times. The output file is
self-contained (plates embedded), so you just open it in a browser on
the mini display. Re-run the script whenever you want fresh data.

Usage (double-click run_board.bat, or from a terminal):
    python build_live_board.py [--db PATH] [--plates DIR] [--out PATH]

No third-party packages needed: only Python's standard library.
If --db is omitted, the script looks for birdnet.db next to the script,
in C:\\birdnet-go, and in any birdnet-go-windows-amd64-* folder under
Downloads, and reports every place it searched if it finds nothing.
"""

import argparse
import importlib
import base64
import glob
import json
import os
import hashlib
import re
import sqlite3
import struct
import sys
from datetime import date, datetime, time, timedelta, timezone
from time import time as epoch_now

# The bird list lives in plates.json next to this script, one entry per plate:
#   "catbird": {"common": "Gray Catbird", "sci": "Dumetella carolinensis",
#               "cm": 22, "len": 640, "aliases": [...], "trunk": false}
# To add a bird, add its picture to cutouts/ and its entry to plates.json
# (plate-tools/add_plate.py does both). No code changes needed.
HERE = os.path.dirname(os.path.abspath(__file__))
PLATES = {}        # lowercase common name or alias -> (plate key, scientific name)
PLATE_BY_SCI = {}  # lowercase scientific name -> (plate key, scientific name)
SCI_TO_COMMON = {}  # lowercase scientific name -> display name
SIZE_CM = {}       # plate key -> typical bill-to-tail length in cm
PLATE_LEN = {}     # plate key -> bird length in pixels of its cutout
TRUNK_KEYS = set()  # plates whose trunk is cropped square top and bottom
PLATE_VARIANTS = {}  # plate key -> [other plate keys for the same species]
BEAK = {}          # plate key -> [x, y, "L"/"R"]: bill tip as fractions of the cutout
MASK = {}          # plate key -> {"c", "r", "b"}: the picture's outline as a coarse grid
PLATE_PROBLEMS = []


def load_plates(path):
    """Fill the tables above from plates.json. A bad entry is skipped and
    reported; it never stops the other birds from loading."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        entries = data["plates"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        PLATE_PROBLEMS.append("plates.json could not be read (%s)" % exc)
        return
    for key, e in entries.items():
        try:
            common, sci = e["common"].strip(), e["sci"].strip()
            SIZE_CM[key] = float(e.get("cm", 20))
            if e.get("len"):
                PLATE_LEN[key] = float(e["len"])
            if e.get("trunk"):
                TRUNK_KEYS.add(key)
            mk = e.get("mask")
            if isinstance(mk, dict) and mk.get("b") and mk.get("c") and mk.get("r"):
                MASK[key] = {"c": int(mk["c"]), "r": int(mk["r"]), "b": str(mk["b"])}
            bk = e.get("beak")
            if isinstance(bk, list) and len(bk) == 3:
                BEAK[key] = [float(bk[0]), float(bk[1]), "L" if bk[2] == "L" else "R"]
            if e.get("variant_of"):
                # A second picture of a species already in the list (the
                # female, a winter plumage). The board alternates by day.
                PLATE_VARIANTS.setdefault(e["variant_of"], []).append(key)
                continue
            for name in [common] + list(e.get("aliases", [])):
                PLATES[name.strip().lower()] = (key, sci)
            PLATE_BY_SCI[sci.lower()] = (key, sci)
            SCI_TO_COMMON[sci.lower()] = common
        except (KeyError, AttributeError, ValueError, TypeError) as exc:
            PLATE_PROBLEMS.append("plates.json: skipped %r (%s)" % (key, exc))


load_plates(os.path.join(HERE, "plates.json"))
_PLATES_MTIME = [None]


def reload_plates_if_changed():
    """Long-running callers (the board server) pick up new plates without a restart."""
    path = os.path.join(HERE, "plates.json")
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return
    if _PLATES_MTIME[0] == mtime:
        return
    for table in (PLATES, PLATE_BY_SCI, SCI_TO_COMMON, SIZE_CM, PLATE_LEN, PLATE_VARIANTS, BEAK, MASK):
        table.clear()
    TRUNK_KEYS.clear()
    del PLATE_PROBLEMS[:]
    load_plates(path)
    add_other_names()
    _PLATES_MTIME[0] = mtime

# Movement-layer geometry for the two animated birds (fractions of the
# base image). Same numbers as the dashboard demo; percentages in the
# page are relative, so they line up at any display size.
ANIMATED = {
    "nuthatch": {
        "tail_bbox": (0.19, 0.29, 0.345, 0.49),
        "tail_pivot": (0.34, 0.39),
        "head_bbox": (0.55, 0.35, 0.96, 0.72),
        "head_pivot": (0.64, 0.60),
        "bg": "#fcefe1",
    },
}


def profile_search():
    """Search the whole user profile for birdnet.db (depth-capped).

    Used only when the usual spots miss: the BirdNET-Go folder may
    have been extracted under a different name or moved. Returns
    matches newest-first, so a live database beats a stale copy.
    """
    home = os.path.expanduser("~")
    found = []
    skip = {"AppData"}
    for root, dirs, files in os.walk(home):
        rel = os.path.relpath(root, home)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        if depth > 4:
            dirs[:] = []
            continue
        dirs[:] = [d for d in dirs
                   if d not in skip and not d.startswith(".")]
        if "birdnet.db" in files:
            found.append(os.path.join(root, "birdnet.db"))
    found.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    return found


def find_db(explicit, deep=True):
    if explicit:
        return explicit, [explicit], False
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = []
    if SET.get("birdnet_folder"):
        candidates.append(os.path.join(SET["birdnet_folder"], "birdnet.db"))
    candidates += [
        os.path.join(here, "birdnet.db"),
        # A "Birdnet" or "birdnet-go" folder sitting next to this kit
        # (e.g. both on the Desktop)
        os.path.normpath(os.path.join(here, "..", "Birdnet", "birdnet.db")),
        os.path.normpath(os.path.join(here, "..", "birdnet-go", "birdnet.db")),
        os.path.join(here, "birdnet-go", "birdnet.db"),
        os.path.join(os.path.expanduser("~"), "birdnet-go", "birdnet.db"),
        # Linux / Raspberry Pi installs
        os.path.join(os.path.expanduser("~"), "birdnet-go-app", "data", "birdnet.db"),
        os.path.join(os.path.expanduser("~"), "birdnet-go", "data", "birdnet.db"),
        "/opt/birdnet-go/data/birdnet.db",
    ]
    if os.name == "nt":
        candidates.append(r"C:\birdnet-go\birdnet.db")
    candidates = list(dict.fromkeys(candidates))       # each place once
    downloads = os.path.join(os.path.expanduser("~"), "Downloads")
    candidates += sorted(
        glob.glob(os.path.join(downloads, "birdnet-go-windows-amd64-*",
                                "birdnet.db")))
    candidates += sorted(
        glob.glob(os.path.join(downloads, "birdnet-go-*", "birdnet.db")))
    for path in candidates:
        if os.path.exists(path):
            return path, candidates, False
    if not deep:
        return None, candidates, False
    print("Not in the usual spots; searching your whole user profile "
          "for birdnet.db (this can take a minute)...")
    found = profile_search()
    if found:
        if len(found) > 1:
            print("Found several copies; using the most recently changed:")
            for path in found:
                print("  " + path)
        return found[0], candidates, True
    return None, candidates, True


def parse_time(value):
    """BirdNET-Go time value -> aware UTC datetime (or None)."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        if value > 1e11:  # milliseconds rather than seconds
            value = value / 1000.0
        return datetime.fromtimestamp(value, tz=timezone.utc)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M",
                    "%Y/%m/%d %H:%M:%S"):
            try:
                dt = datetime.strptime(text, fmt)
                break
            except ValueError:
                continue
        else:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def to_eastern(dt_utc):
    """UTC datetime -> the board's local time: settings.ini's timezone if set,
    otherwise this computer's own time zone. (Name kept from the original.)"""
    tz = SET.get("timezone") if "SET" in globals() else ""
    if tz:
        try:
            from zoneinfo import ZoneInfo
            return dt_utc.astimezone(ZoneInfo(tz))
        except Exception:
            pass
    try:
        return dt_utc.astimezone()
    except Exception:
        pass
    year = dt_utc.year

    def nth_sunday(month, n):
        d = date(year, month, 1)
        return d + timedelta(days=(6 - d.weekday()) % 7 + 7 * (n - 1))

    dst_start = datetime.combine(nth_sunday(3, 2), time(7, 0),
                                 tzinfo=timezone.utc)
    dst_end = datetime.combine(nth_sunday(11, 1), time(6, 0),
                               tzinfo=timezone.utc)
    offset = -4 if dst_start <= dt_utc < dst_end else -5
    return (dt_utc + timedelta(hours=offset)).replace(tzinfo=None)


def fmt_time(dt):
    h, m = dt.hour, dt.minute
    return "%d:%02d %s" % (h % 12 or 12, m, "AM" if h < 12 else "PM")


# Species to keep off the board (lowercase common or scientific names).
# Filled from ignore-species.txt next to this script, for false positives.
IGNORED = set()


def load_ignored(folder):
    """Read ignore-species.txt: one name per line, '#' starts a comment.

    A name followed by a date (Eurasian Collared-Dove 2026-10-27) drops that
    bird on that day only, e.g. a false hit while the mic was indoors; on any
    other day it shows as usual. Stored as "name@date"."""
    path = os.path.join(folder, "ignore-species.txt")
    names = set()
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                name = line.split("#", 1)[0].strip().lower()
                m = re.match(r"^(.*?)\s+(\d{4}-\d{2}-\d{2})$", name)
                if m:
                    name = m.group(1).strip() + "@" + m.group(2)
                if name:
                    names.add(name)
    except OSError:
        pass
    return names


# Fun facts for the full-screen new-bird card: facts.json next to this script,
# {"Scientific name": "one or two sentences"}. A bird without a line still gets
# its card, just without a fact. Reloaded whenever the file changes.
_FACTS = {"mtime": None, "by_sci": {}}


def fact_for(folder, sci):
    path = os.path.join(folder, "facts.json")
    try:
        mtime = os.path.getmtime(path)
        if _FACTS["mtime"] != mtime:
            with open(path, encoding="utf-8") as f:
                raw = json.load(f)
            _FACTS["by_sci"] = {k.strip().lower(): v.strip() for k, v in raw.items()
                                if isinstance(v, str) and not k.startswith("_")}
            _FACTS["mtime"] = mtime
    except (OSError, ValueError, AttributeError):
        pass
    return _FACTS["by_sci"].get((sci or "").strip().lower(), "")


# Bird calls for the new-bird card: sounds/<genus-species>.mp3 next to this script
# (fetched from xeno-canto by get-bird-sounds.ps1), with sounds/credits.json
# {"genus-species": "who recorded it, XC number, licence"}. A bird without a
# file simply has no call.
_SOUNDS = {"mtime": None, "credits": {}}


def sound_slug(sci):
    return re.sub(r"[^a-z]+", "-", (sci or "").strip().lower()).strip("-")


def sound_for(folder, sci):
    slug = sound_slug(sci)
    if not slug:
        return None
    path = os.path.join(folder, "sounds", slug + ".mp3")
    try:
        mtime = int(os.path.getmtime(path))
    except OSError:
        return None
    cpath = os.path.join(folder, "sounds", "credits.json")
    try:
        cm = os.path.getmtime(cpath)
        if _SOUNDS["mtime"] != cm:
            with open(cpath, encoding="utf-8") as f:
                raw = json.load(f)
            _SOUNDS["credits"] = {k: v for k, v in raw.items() if isinstance(v, str)}
            _SOUNDS["mtime"] = cm
    except (OSError, ValueError, AttributeError):
        pass
    return "sounds/%s.mp3?v=%d" % (slug, mtime), _SOUNDS["credits"].get(slug, "")


def voice_for(folder, sci):
    """The pre-recorded announcement (made by make_voices.py), if there is one."""
    slug = sound_slug(sci)
    path = os.path.join(folder, "sounds", "voice", slug + ".mp3")
    try:
        return "sounds/voice/%s.mp3?v=%d" % (slug, int(os.path.getmtime(path)))
    except OSError:
        return None


# Common names of species whose very first detection (ever, in the database)
# is today. Filled by finish_today(); a "first time heard here" gets the bigger card.
LIFERS = set()


def pretty_name(name):
    """'white-breasted nuthatch' -> 'White-breasted Nuthatch'."""
    return " ".join(w[:1].upper() + w[1:] for w in name.split())


# (SCI_TO_COMMON is filled from plates.json above; the table below adds
# English names for birds that have no plate yet.)

# Common names for other birds you are likely to hear in the mid-Atlantic,
# so the "Also heard" line reads in English. Add more as they turn up.
OTHER_BIRDS = """
Dumetella carolinensis=Gray Catbird; Mimus polyglottos=Northern Mockingbird;
Toxostoma rufum=Brown Thrasher; Sturnus vulgaris=European Starling;
Melospiza melodia=Song Sparrow; Spizella passerina=Chipping Sparrow;
Zonotrichia albicollis=White-throated Sparrow; Junco hyemalis=Dark-eyed Junco;
Spizella pusilla=Field Sparrow; Pipilo erythrophthalmus=Eastern Towhee;
Agelaius phoeniceus=Red-winged Blackbird; Quiscalus quiscula=Common Grackle;
Molothrus ater=Brown-headed Cowbird; Icterus galbula=Baltimore Oriole;
Icterus spurius=Orchard Oriole; Sialia sialis=Eastern Bluebird;
Hylocichla mustelina=Wood Thrush; Catharus guttatus=Hermit Thrush;
Catharus fuscescens=Veery; Sayornis phoebe=Eastern Phoebe;
Myiarchus crinitus=Great Crested Flycatcher; Contopus virens=Eastern Wood-Pewee;
Tyrannus tyrannus=Eastern Kingbird; Archilochus colubris=Ruby-throated Hummingbird;
Vireo olivaceus=Red-eyed Vireo; Vireo flavifrons=Yellow-throated Vireo;
Vireo solitarius=Blue-headed Vireo; Vireo griseus=White-eyed Vireo;
Corthylio calendula=Ruby-crowned Kinglet; Regulus satrapa=Golden-crowned Kinglet;
Certhia americana=Brown Creeper; Troglodytes aedon=House Wren;
Troglodytes hiemalis=Winter Wren; Sitta canadensis=Red-breasted Nuthatch;
Spinus pinus=Pine Siskin; Haemorhous purpureus=Purple Finch;
Poecile atricapillus=Black-capped Chickadee; Setophaga pinus=Pine Warbler;
Setophaga coronata=Yellow-rumped Warbler; Geothlypis trichas=Common Yellowthroat;
Seiurus aurocapilla=Ovenbird; Setophaga ruticilla=American Redstart;
Mniotilta varia=Black-and-white Warbler; Setophaga americana=Northern Parula;
Setophaga citrina=Hooded Warbler; Geothlypis formosa=Kentucky Warbler;
Pheucticus ludovicianus=Rose-breasted Grosbeak; Passerina cyanea=Indigo Bunting;
Piranga olivacea=Scarlet Tanager; Bombycilla cedrorum=Cedar Waxwing;
Hirundo rustica=Barn Swallow; Tachycineta bicolor=Tree Swallow;
Chaetura pelagica=Chimney Swift; Colaptes auratus=Northern Flicker;
Dryocopus pileatus=Pileated Woodpecker; Sphyrapicus varius=Yellow-bellied Sapsucker;
Dryobates villosus=Hairy Woodpecker; Buteo lineatus=Red-shouldered Hawk;
Buteo jamaicensis=Red-tailed Hawk; Accipiter cooperii=Cooper's Hawk;
Accipiter striatus=Sharp-shinned Hawk; Cathartes aura=Turkey Vulture;
Coragyps atratus=Black Vulture; Branta canadensis=Canada Goose;
Anas platyrhynchos=Mallard; Ardea herodias=Great Blue Heron;
Charadrius vociferus=Killdeer; Strix varia=Barred Owl;
Bubo virginianus=Great Horned Owl; Megascops asio=Eastern Screech-Owl;
Antrostomus vociferus=Eastern Whip-poor-will; Chordeiles minor=Common Nighthawk;
Columba livia=Rock Pigeon; Passer domesticus=House Sparrow;
Meleagris gallopavo=Wild Turkey; Megaceryle alcyon=Belted Kingfisher;
Empidonax virescens=Acadian Flycatcher; Polioptila caerulea=Blue-gray Gnatcatcher;
Coccyzus americanus=Yellow-billed Cuckoo; Sturnella magna=Eastern Meadowlark;
Falco sparverius=American Kestrel; Passerculus sandwichensis=Savannah Sparrow;
Melospiza georgiana=Swamp Sparrow; Passerella iliaca=Fox Sparrow;
Melospiza lincolnii=Lincoln's Sparrow; Euphagus carolinus=Rusty Blackbird;
Anthus rubescens=American Pipit; Eremophila alpestris=Horned Lark;
Coccothraustes vespertinus=Evening Grosbeak; Spizelloides arborea=American Tree Sparrow;
Setophaga palmarum=Palm Warbler; Setophaga virens=Black-throated Green Warbler;
Setophaga caerulescens=Black-throated Blue Warbler; Corvus corax=Common Raven;
Circus hudsonius=Northern Harrier; Haliaeetus leucocephalus=Bald Eagle;
Pandion haliaetus=Osprey; Scolopax minor=American Woodcock;
Loxia curvirostra=Red Crossbill; Bonasa umbellus=Ruffed Grouse;
Falco peregrinus=Peregrine Falcon; Falco columbarius=Merlin;
Buteo platypterus=Broad-winged Hawk; Accipiter gentilis=Northern Goshawk;
Aquila chrysaetos=Golden Eagle; Tyto alba=Barn Owl;
Aegolius acadicus=Northern Saw-whet Owl; Asio otus=Long-eared Owl;
Cygnus olor=Mute Swan; Aix sponsa=Wood Duck; Anas rubripes=American Black Duck;
Butorides virescens=Green Heron; Ardea alba=Great Egret;
Larus delawarensis=Ring-billed Gull; Larus argentatus=Herring Gull;
Zonotrichia leucophrys=White-crowned Sparrow; Pooecetes gramineus=Vesper Sparrow;
Setophaga petechia=Yellow Warbler; Setophaga magnolia=Magnolia Warbler;
Setophaga discolor=Prairie Warbler; Leiothlypis ruficapilla=Nashville Warbler;
Parkesia noveboracensis=Northern Waterthrush; Catharus ustulatus=Swainson's Thrush;
Dolichonyx oryzivorus=Bobolink; Empidonax traillii=Willow Flycatcher;
Empidonax minimus=Least Flycatcher; Melanerpes erythrocephalus=Red-headed Woodpecker;
Streptopelia decaocto=Eurasian Collared-Dove;
Rallus crepitans=Clapper Rail; Rallus limicola=Virginia Rail; Porzana carolina=Sora;
Gallinula galeata=Common Gallinule; Fulica americana=American Coot;
Botaurus lentiginosus=American Bittern; Ardea herodias=Great Blue Heron;
Egretta thula=Snowy Egret; Egretta caerulea=Little Blue Heron; Bubulcus ibis=Cattle Egret;
Phalacrocorax auritus=Double-crested Cormorant; Anhinga anhinga=Anhinga;
Branta canadensis=Canada Goose; Anas platyrhynchos=Mallard; Anas crecca=Green-winged Teal;
Anas discors=Blue-winged Teal; Aythya affinis=Lesser Scaup; Bucephala albeola=Bufflehead;
Mergus merganser=Common Merganser; Podilymbus podiceps=Pied-billed Grebe;
Haliaeetus leucocephalus=Bald Eagle; Pandion haliaetus=Osprey; Cathartes aura=Turkey Vulture;
Coragyps atratus=Black Vulture; Accipiter striatus=Sharp-shinned Hawk;
Circus hudsonius=Northern Harrier; Falco sparverius=American Kestrel;
Meleagris gallopavo=Wild Turkey; Colinus virginianus=Northern Bobwhite;
Bonasa umbellus=Ruffed Grouse; Sphyrapicus varius=Yellow-bellied Sapsucker;
Colaptes auratus=Northern Flicker; Contopus virens=Eastern Wood-Pewee;
Sayornis phoebe=Eastern Phoebe; Tyrannus tyrannus=Eastern Kingbird;
Vireo olivaceus=Red-eyed Vireo; Vireo griseus=White-eyed Vireo;
Vireo flavifrons=Yellow-throated Vireo; Vireo gilvus=Warbling Vireo;
Corvus brachyrhynchos=American Crow; Corvus ossifragus=Fish Crow;
Progne subis=Purple Martin; Tachycineta bicolor=Tree Swallow;
Stelgidopteryx serripennis=Northern Rough-winged Swallow; Hirundo rustica=Barn Swallow;
Poecile carolinensis=Carolina Chickadee; Baeolophus bicolor=Tufted Titmouse;
Sitta canadensis=Red-breasted Nuthatch; Certhia americana=Brown Creeper;
Thryothorus ludovicianus=Carolina Wren; Regulus satrapa=Golden-crowned Kinglet;
Regulus calendula=Ruby-crowned Kinglet; Polioptila caerulea=Blue-gray Gnatcatcher;
Sialia sialis=Eastern Bluebird; Turdus migratorius=American Robin;
Hylocichla mustelina=Wood Thrush; Catharus guttatus=Hermit Thrush;
Bombycilla cedrorum=Cedar Waxwing; Icterus galbula=Baltimore Oriole;
Molothrus ater=Brown-headed Cowbird; Sturnella magna=Eastern Meadowlark;
Euphagus carolinus=Rusty Blackbird; Geothlypis trichas=Common Yellowthroat;
Setophaga ruticilla=American Redstart; Setophaga pinus=Pine Warbler;
Setophaga virens=Black-throated Green Warbler; Setophaga palmarum=Palm Warbler;
Setophaga coronata=Yellow-rumped Warbler; Mniotilta varia=Black-and-white Warbler;
Cardellina canadensis=Canada Warbler; Icteria virens=Yellow-breasted Chat;
Piranga olivacea=Scarlet Tanager; Piranga rubra=Summer Tanager;
Cardinalis cardinalis=Northern Cardinal; Pheucticus ludovicianus=Rose-breasted Grosbeak;
Passerina cyanea=Indigo Bunting; Spiza americana=Dickcissel;
Passerculus sandwichensis=Savannah Sparrow; Ammodramus savannarum=Grasshopper Sparrow;
Spinus tristis=American Goldfinch; Columba livia=Rock Pigeon; Zenaida macroura=Mourning Dove;
Chordeiles minor=Common Nighthawk; Antrostomus vociferus=Eastern Whip-poor-will;
Megaceryle alcyon=Belted Kingfisher; Melanerpes carolinus=Red-bellied Woodpecker;
Dryobates pubescens=Downy Woodpecker; Dryobates villosus=Hairy Woodpecker;
Megascops asio=Eastern Screech-Owl; Bubo virginianus=Great Horned Owl;
Actitis macularius=Spotted Sandpiper; Chaetura pelagica=Chimney Swift;
Archilochus colubris=Ruby-throated Hummingbird; Haematopus palliatus=American Oystercatcher;
Leiothlypis celata=Orange-crowned Warbler; Spinus pinus=Pine Siskin;
Carpodacus purpureus=Purple Finch; Haemorhous mexicanus=House Finch;
Haemorhous purpureus=Purple Finch; Thryomanes bewickii=Bewick's Wren;
Troglodytes hiemalis=Winter Wren; Troglodytes aedon=House Wren;
Dumetella carolinensis=Gray Catbird; Mimus polyglottos=Northern Mockingbird;
Buteo lineatus=Red-shouldered Hawk; Buteo platypterus=Broad-winged Hawk;
Accipiter cooperii=Cooper's Hawk; Strix varia=Barred Owl; Leuconotopicus villosus=Hairy Woodpecker
"""
def add_other_names():
    """English names for birds with no plate. Called again after every plate
    reload, which clears SCI_TO_COMMON (otherwise the board server would fall
    back to Latin names for these birds)."""
    for _pair in OTHER_BIRDS.replace("\n", " ").split(";"):
        if "=" in _pair:
            _sci, _common = _pair.split("=", 1)
            SCI_TO_COMMON.setdefault(_sci.strip().lower(), _common.strip())


add_other_names()


COMMON_NAMES_FILE = os.path.join(HERE, "common-names.json")
_BN_NAMES = {"at": 0.0, "map": None}


def birdnet_common_names(want=(), port=8080):
    """lowercase scientific name -> English name, straight from BirdNET-Go.

    BirdNET-Go knows the English name of every species it can detect. When a
    bird turns up that none of our own tables name, ask its local web API
    (at most once a minute) and remember the answers in common-names.json, so
    the names stay put even while BirdNET-Go is stopped.
    """
    m = _BN_NAMES["map"]
    if m is None:
        m = {}
        try:
            with open(COMMON_NAMES_FILE, encoding="utf-8") as f:
                m.update({k.lower(): v for k, v in json.load(f).items() if v})
        except (OSError, ValueError, AttributeError):
            pass
        _BN_NAMES["map"] = m
    missing = [w for w in want if w not in m]
    if not missing or epoch_now() - _BN_NAMES["at"] < 60:
        return m
    _BN_NAMES["at"] = epoch_now()
    import urllib.parse
    import urllib.request
    base = "http://127.0.0.1:%d/api/v2/" % port
    added = False

    def get(path):
        with urllib.request.urlopen(base + path, timeout=3) as r:
            return json.loads(r.read().decode("utf-8"))

    try:
        for row in get("analytics/species/summary") or []:
            sci = (row.get("scientific_name") or "").strip()
            com = (row.get("common_name") or "").strip()
            if sci and com and sci.lower() not in m:
                m[sci.lower()] = com
                added = True
    except Exception:
        pass
    for w in missing:
        if w in m:
            continue
        try:   # one species at a time, for anything the summary missed
            row = get("species?scientific_name=" + urllib.parse.quote(w))
            com = (row.get("common_name") or "").strip()
            if com:
                m[w] = com
                added = True
        except Exception:
            pass
    if added:
        try:
            tmp = COMMON_NAMES_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(m, f, indent=1, sort_keys=True, ensure_ascii=False)
            os.replace(tmp, COMMON_NAMES_FILE)
        except OSError:
            pass
    return m


def read_label_rows(cur, tables):
    """Read the newer BirdNET-Go layout.

    Here detections carry a label_id that points at labels.scientific_name
    (there is no common name column), and detected_at is Unix time.
    Returns [(common, sci, when), ...]. Common names come from the plate
    list, then from BirdNET-Go's own dynamic_thresholds table (it keeps
    lowercase common names for species it has seen); a species with
    neither falls back to its scientific name.
    """
    names = dict(SCI_TO_COMMON)
    if "dynamic_thresholds" in tables:
        try:
            for common, sci in cur.execute(
                    "SELECT species_name, scientific_name "
                    "FROM dynamic_thresholds"):
                if common and sci and sci.strip().lower() not in names:
                    names[sci.strip().lower()] = pretty_name(common.strip())
        except sqlite3.Error:
            pass
    label_cols = [r[1].lower() for r in cur.execute("PRAGMA table_info(labels)")]
    where = "d.detected_at IS NOT NULL"
    if "label_type_id" in label_cols and "label_types" in tables:
        # Only real species; skip BirdNET's noise / human / music labels
        where += (" AND l.label_type_id IN "
                  "(SELECT id FROM label_types WHERE name = 'species')")
    if "detection_reviews" in tables:
        # Detections you marked as a false positive in BirdNET-Go stay off
        where += (" AND d.id NOT IN (SELECT detection_id FROM "
                  "detection_reviews WHERE lower(verified) LIKE '%false%')")
    raw = []
    for sci, when in cur.execute(
            "SELECT l.scientific_name, d.detected_at FROM detections d "
            "JOIN labels l ON l.id = d.label_id WHERE " + where):
        if sci and sci.strip():
            raw.append((sci.strip(), when))
    unnamed = sorted({sci.lower() for sci, _ in raw if sci.lower() not in names})
    if unnamed:
        bn = birdnet_common_names(unnamed)
        for key in unnamed:
            if bn.get(key):
                names[key] = bn[key]
    return [(names.get(sci.lower(), sci), sci, when) for sci, when in raw]


def load_today(db_path):
    """Return (today_local, [(common, sci, count, first, last), ...]).

    Schema-tolerant: BirdNET-Go versions differ in whether detections
    carry names directly or reference a species/labels table, so the
    columns are detected at runtime instead of assumed.
    """
    con = sqlite3.connect(db_path, timeout=10)
    cur = con.cursor()
    cur.execute("PRAGMA query_only = ON")  # this script only ever reads
    tables = [r[0] for r in cur.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")]
    if "detections" not in tables:
        raise SystemExit("birdnet.db has no 'detections' table. Tables "
                         "found: %s" % ", ".join(tables))
    cols = [r[1] for r in cur.execute("PRAGMA table_info(detections)")]
    low = {c.lower(): c for c in cols}
    if "labels" in tables and "label_id" in low and "detected_at" in low:
        # Newer layout; an empty table just means no birds yet
        return finish_today(con, cols, read_label_rows(cur, tables),
                            allow_empty=True)
    time_col = None
    for key in low:
        if "time" in key or "date" in key or key == "begin":
            time_col = low[key]
            break
    if not time_col:
        raise SystemExit("Could not find a time column in detections. "
                         "Columns: %s" % ", ".join(cols))
    common_col = low.get("commonname") or low.get("common_name")
    sci_col = low.get("scientificname") or low.get("scientific_name")
    rows = []
    if common_col:
        query = ('SELECT "%s", %s, "%s" FROM detections'
                 % (common_col,
                    ('"%s"' % sci_col) if sci_col else "NULL",
                    time_col))
        rows = cur.execute(query).fetchall()
    else:
        id_col = (low.get("speciesid") or low.get("species_id")
                  or low.get("species"))
        mapping = {}
        for table in tables:
            if table == "detections":
                continue
            tcols = [r[1] for r in cur.execute(
                "PRAGMA table_info(%s)" % table)]
            tlow = {c.lower(): c for c in tcols}
            tcommon = tlow.get("commonname") or tlow.get("common_name")
            tsci = tlow.get("scientificname") or tlow.get("scientific_name")
            tid = tlow.get("id")
            if not tcommon:
                continue
            for rec in cur.execute('SELECT * FROM "%s"' % table):
                d = dict(zip(tcols, rec))
                if tid is not None:
                    mapping[d[tid]] = (d.get(tcommon), d.get(tsci))
                if tsci is not None:
                    mapping[d[tsci]] = (d.get(tcommon), d.get(tsci))
        if id_col and mapping:
            for key, when in cur.execute(
                    'SELECT "%s", "%s" FROM detections' % (id_col, time_col)):
                pair = mapping.get(key)
                if pair:
                    rows.append((pair[0], pair[1], when))
        elif id_col:
            for key, when in cur.execute(
                    'SELECT "%s", "%s" FROM detections' % (id_col, time_col)):
                rows.append((key, None, when))
    return finish_today(con, cols, rows)


def finish_today(con, cols, rows, allow_empty=False):
    """Keep today's rows (Eastern time) and group them by species."""
    con.close()
    if not rows and not allow_empty:
        raise SystemExit("No rows read from detections (columns: %s). "
                         "Send this line to Meta and the schema will be "
                         "matched." % ", ".join(cols))
    now_local = to_eastern(datetime.now(timezone.utc))
    today = now_local.date()
    grouped = {}
    first_day = {}
    for common, sci, when in rows:
        dt = parse_time(when)
        if dt is None:
            continue
        local = to_eastern(dt)
        name = (common or "").strip()
        if IGNORED:
            day = "@" + local.date().isoformat()
            if (name.lower() + day) in IGNORED or ((sci or "").strip().lower() + day) in IGNORED:
                continue
        if name and (name not in first_day or local.date() < first_day[name]):
            first_day[name] = local.date()
        if local.date() != today:
            continue
        if not name:
            continue
        if name.lower() in IGNORED or (sci or "").strip().lower() in IGNORED:
            continue
        entry = grouped.setdefault(name, {"sci": (sci or "").strip(),
                                          "times": []})
        entry["times"].append(local)
        if sci and not entry["sci"]:
            entry["sci"] = sci.strip()
    LIFERS.clear()
    LIFERS.update(n for n in grouped if first_day.get(n) == today)
    out = []
    for name, entry in grouped.items():
        times = sorted(entry["times"])
        out.append((name, entry["sci"], len(times), times[0], times[-1],
                    times))
    out.sort(key=lambda item: item[3])
    return today, out


def uri(path, mime="image/jpeg"):
    with open(path, "rb") as f:
        return "data:%s;base64," % mime + base64.b64encode(f.read()).decode()


def geom(bbox, pivot):
    return {
        "left": "%.1f%%" % (bbox[0] * 100),
        "top": "%.1f%%" % (bbox[1] * 100),
        "width": "%.1f%%" % ((bbox[2] - bbox[0]) * 100),
        "ox": "%.0f%%" % ((pivot[0] - bbox[0]) / (bbox[2] - bbox[0]) * 100),
        "oy": "%.0f%%" % ((pivot[1] - bbox[1]) / (bbox[3] - bbox[1]) * 100),
    }


import board_settings as _bs
SET = importlib.reload(_bs).S          # settings.ini, re-read whenever the builder reloads
WHERE = SET["place"]


def image_size(data):
    """(width, height) of a PNG or JPEG from its bytes, without Pillow."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return struct.unpack(">II", data[16:24])
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            seg = struct.unpack(">H", data[i + 2:i + 4])[0]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return w, h
            i += 2 + seg
    return None


def load_cut_meta(cut_dir):
    try:
        with open(os.path.join(cut_dir, "meta.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def bird_art(key, plates_dir, cut_dir, meta, embed=True):
    """(data URI, width, height, bird length in px) for a species, or None.

    Prefers the transparent cutout in the cutouts folder; falls back to the
    flat sheet-<key>.jpg plate if no cutout exists yet.
    """
    cut = os.path.join(cut_dir, key + ".png")
    if os.path.exists(cut):
        with open(cut, "rb") as f:
            data = f.read()
        size = image_size(data)
        if size:
            body = (PLATE_LEN.get(key)
                    or (meta.get(key) or {}).get("len") or max(size) * 0.9)
            src = ("data:image/png;base64," + base64.b64encode(data).decode()
                   if embed else "cutouts/%s.png?v=%d" % (key, int(os.path.getmtime(cut))))
            return (src, size[0], size[1], body)
    sheet = os.path.join(plates_dir, "sheet-%s.jpg" % key)
    if os.path.exists(sheet):
        with open(sheet, "rb") as f:
            data = f.read()
        size = image_size(data)
        if size:
            return ("data:image/jpeg;base64," + base64.b64encode(data).decode(),
                    size[0], size[1], max(size) * 0.85)
    return None


def load_sun(db_path, today):
    """Today's [sunrise, sunset] in Unix seconds from BirdNET-Go, or None."""
    try:
        con = sqlite3.connect(db_path, timeout=10)
        con.execute("PRAGMA query_only = ON")
        row = con.execute("SELECT sunrise, sunset FROM daily_events "
                          "WHERE date = ?", (today.isoformat(),)).fetchone()
        con.close()
        if row and row[0] and row[1]:
            return [int(row[0]), int(row[1])]
    except Exception:
        pass
    return None


STYLE = r"""
  :root {
    --u: clamp(11px, 2.05vmin, 17px);
    --paper: #faf8f2;
    --paper-edge: #ece8dc;
    --ink: #232b31;
    --ink-soft: #666c70;
    --rule: #bdb9ac;
    --mark: #3d6a8a;
    --card: #f5eedc;
    --card-edge: #d8cdb0;
  }
  /* TV look (add ?tv to the address): a deeper paper and darker ink so a TV,
     which brightens everything, does not wash the whites out. ?tv=0 turns it off. */
  html.tv {
    --paper: #e8dec4; --paper-edge: #d7c9a8; --ink: #15120d; --ink-soft: #3b3528;
    --rule: #8a7f66; --mark: #24506f; --card: #efe5cb; --card-edge: #b4a47c;
  }
  html.tv body { background: var(--paper); }
  html.tv body::before { display: none; }
  html.tv .cap, html.tv .where, html.tv .count, html.tv .upd, html.tv .hint { font-weight: 600; }
  * { box-sizing: border-box; }
  html, body { height: 100%; margin: 0; }
  body {
    font-family: "Gill Sans", "Gill Sans MT", Optima, Candara, "Segoe UI",
      system-ui, sans-serif;
    font-size: var(--u); line-height: 1.3; color: var(--ink);
    background: radial-gradient(ellipse 85% 80% at 50% 46%,
      var(--paper) 58%, var(--paper-edge) 100%);
    display: grid; grid-template-rows: auto minmax(0, 1fr) auto;
    height: 100vh; height: 100dvh; height: var(--appH, 100dvh); overflow: hidden;
    padding: env(safe-area-inset-top) env(safe-area-inset-right)
      env(safe-area-inset-bottom) env(safe-area-inset-left);
    -webkit-tap-highlight-color: transparent; user-select: none;
    -webkit-user-select: none;
  }
  body::before {
    content: ""; position: fixed; inset: 0; pointer-events: none;
    opacity: .5; mix-blend-mode: multiply;
    background-image: url("data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='200' height='200'><filter id='n'><feTurbulence type='fractalNoise' baseFrequency='.85' numOctaves='2' stitchTiles='stitch'/><feColorMatrix values='0 0 0 0 .45  0 0 0 0 .4  0 0 0 0 .3  0 0 0 .16 0'/></filter><rect width='100%25' height='100%25' filter='url(%23n)'/></svg>");
  }
  .masthead {
    display: flex; justify-content: space-between; align-items: flex-end;
    margin: 0 calc(var(--u) * 1.8); padding: calc(var(--u) * 1.1) 0 calc(var(--u) * .65);
    border-bottom: 1px solid var(--rule); position: relative;
  }
  h1 { margin: 0; font-size: calc(var(--u) * 2.05); font-weight: 500;
    letter-spacing: .01em; line-height: 1.05; }
  .masthead p { margin: 0; }
  .where { margin-top: calc(var(--u) * .3) !important; font-size: .92em;
    color: var(--ink-soft); }
  .when { text-align: right; }
  /* Weather corner: painted picture of the day's weather + temperature now, set off from the date by a rule */
  .wxdefs { position: absolute; width: 0; height: 0; overflow: hidden; }
  .mast-r { display: flex; align-items: flex-end; gap: calc(var(--u) * 1.1); min-width: 0; }
  .wx { display: flex; align-items: center; gap: calc(var(--u) * .45); align-self: stretch;
    padding-right: calc(var(--u) * 1.1); border-right: 1px solid var(--rule); }
  .wx[hidden] { display: none; }
  .wx svg { width: calc(var(--u) * 3.6); height: calc(var(--u) * 3.6); flex: none; overflow: visible; }
  .wx-t { font-size: calc(var(--u) * 2.05); font-weight: 500; line-height: 1; letter-spacing: -.01em; white-space: nowrap; }
  .wx-t sup { font-size: .5em; vertical-align: .75em; margin-left: .04em; }
  @media (max-width: 460px) {
    .mast-r { gap: calc(var(--u) * .8); }
    .wx { padding-right: calc(var(--u) * .8); gap: calc(var(--u) * .3); }
    .wx svg { width: calc(var(--u) * 3); height: calc(var(--u) * 3); }
    .wx-t { font-size: calc(var(--u) * 1.75); }
  }
  .when .count { color: var(--ink-soft); font-size: .92em; margin-top: calc(var(--u) * .2); }
  .stage { position: relative; margin: 0 calc(var(--u) * 1.8); overflow: visible;
    touch-action: pan-y; }
  .page { position: absolute; inset: 0; opacity: 0; pointer-events: none;
    transition: opacity .7s ease; }
  .page.on { opacity: 1; pointer-events: auto; }
  .bird { position: absolute; display: flex; flex-direction: column;
    align-items: center; background: none; border: 0; padding: 0; margin: 0;
    font: inherit; color: inherit; cursor: pointer; text-align: center;
    touch-action: manipulation; border-radius: 4px; }
  .bird img { display: block; height: auto; pointer-events: none; }
  .bird:focus-visible, .dot:focus-visible, .close:focus-visible {
    outline: 2px solid var(--mark); outline-offset: 3px; }
  .bird:active img { transform: translateY(1px); }
  .cap { margin-top: calc(var(--u) * .2); line-height: 1.18; }
  .cap::before { content: ""; display: block; width: 1px; height: calc(var(--u) * .65);
    background: var(--rule); margin: 0 auto calc(var(--u) * .3); }
  .cap { white-space: nowrap; }
  .cap b { display: block; font-weight: 600; }
  .cap span { display: block; font-size: .88em; color: var(--ink-soft); }
  .caps1 .cap { font-size: .86em; }
  .caps1 .cap span { display: none; }
  .caps0 .cap { display: none; }
  .caps0 .bird { border-radius: 8px; }
  .intro .page.on .bird { animation: settle .9s cubic-bezier(.2, .7, .2, 1) both;
    animation-delay: calc(var(--i) * 90ms); }
  @keyframes settle { from { opacity: 0; transform: translateY(calc(var(--u) * .7)); }
    to { opacity: 1; transform: none; } }
  /* Now and then a little puff of notes rises from the beak (see chirpTick) */
  .notes { position: absolute; width: 0; height: 0; pointer-events: none; display: none; z-index: 2; }
  .bird.chirp .notes { display: block; }
  .notes.two i:nth-child(3) { display: none; }
  .notes i { position: absolute; left: .05em; top: -.8em; font-style: normal; font-weight: 700; line-height: 1;
    color: var(--mark); filter: saturate(1.4) brightness(.8);
    text-shadow: 0 0 2px var(--paper), 0 0 5px var(--paper), 0 0 9px var(--paper);
    opacity: 0; --dx: 1; }
  .notes.left i { left: -.75em; --dx: -1; }
  .notes.flat i { top: -.45em; }
  @media (prefers-reduced-motion: no-preference) {
    .bird.chirp .notes i { animation: sing 2.4s ease-out both; }
    .bird.chirp .notes i:nth-child(2) { animation-delay: .55s; font-size: .82em; }
    .bird.chirp .notes i:nth-child(3) { animation-delay: 1.15s; font-size: .9em; }
    .bird.chirp .notes.flat i { animation-name: sing-flat; }
  }
  @media (prefers-reduced-motion: reduce) { .bird.chirp .notes i:first-child { opacity: .85; } }
  @keyframes sing-flat {
    0% { opacity: 0; transform: translate(0, .1em) scale(.55); }
    15% { opacity: 1; }
    60% { opacity: .9; transform: translate(calc(var(--dx) * 1.1em), -.25em) scale(1) rotate(calc(var(--dx) * 10deg)); }
    100% { opacity: 0; transform: translate(calc(var(--dx) * 2em), -.5em) scale(1.05) rotate(calc(var(--dx) * -6deg)); }
  }
  @keyframes sing {
    0% { opacity: 0; transform: translate(0, .2em) scale(.55) rotate(0deg); }
    15% { opacity: 1; }
    60% { opacity: .9; transform: translate(calc(var(--dx) * .8em), -.9em) scale(1) rotate(calc(var(--dx) * 10deg)); }
    100% { opacity: 0; transform: translate(calc(var(--dx) * 1.3em), -1.6em) scale(1.05) rotate(calc(var(--dx) * -6deg)); }
  }
  /* Blank card for a bird with no picture yet */
  .phart { display: block; }
  .phart svg { display: block; width: 100%; height: 100%; }
  .bird.ph .cap b { color: var(--mark); }
  .caps0 .bird.ph .cap { display: block; font-size: .86em; }
  .caps0 .bird.ph .cap span { display: none; }
  /* A bird that was just heard: drops in, rings, glows, and a banner announces it */
  .stage.swap { animation: swapin .6s ease both; }
  @keyframes swapin { from { opacity: .15; } to { opacity: 1; } }
  .bird.arrive { z-index: 3; animation: arrive 1.5s cubic-bezier(.2, .85, .25, 1.1) both; }
  .bird.arrive::before { content: ""; position: absolute; inset: -10px; border-radius: 16px;
    border: 2px solid var(--mark); opacity: 0; pointer-events: none;
    animation: ring 2s ease-out .5s 3; }
  .bird.arrive img, .bird.arrive .phart { animation: glow 6s ease-out both; }
  @keyframes arrive { 0% { opacity: 0; transform: translateY(calc(var(--u) * -4)) scale(.3); }
    55% { opacity: 1; transform: scale(1.14); } 100% { opacity: 1; transform: none; } }
  @keyframes ring { 0% { opacity: .85; transform: scale(.92); } 100% { opacity: 0; transform: scale(1.35); } }
  @keyframes glow { 0%, 35% { filter: drop-shadow(0 0 calc(var(--u) * 1.1) rgba(61, 106, 138, .75)); }
    100% { filter: none; } }
  .banner { position: fixed; left: 50%; top: calc(var(--u) * .9); z-index: 30;
    transform: translate(-50%, -190%); opacity: 0; pointer-events: none;
    background: var(--mark); color: #fff; font-weight: 600; letter-spacing: .01em;
    padding: calc(var(--u) * .6) calc(var(--u) * 1.4); border-radius: 999px;
    box-shadow: 0 6px 22px rgba(35, 43, 49, .3); white-space: nowrap;
    max-width: 94vw; overflow: hidden; text-overflow: ellipsis;
    transition: transform .65s cubic-bezier(.2, .9, .25, 1.15), opacity .4s; }
  .banner.on { transform: translate(-50%, 0); opacity: 1; }
  .info .note { margin: calc(var(--u) * .7) 0 0; color: var(--mark); }
  .info .note:empty { display: none; }
  .m-call { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 10px; margin-top: calc(var(--u) * .7); }
  .m-call[hidden] { display: none; }
  .m-play { display: inline-flex; align-items: center; gap: 7px; font: inherit; font-size: .95em; color: #faf8f2;
    background: var(--mark); border: 1px solid var(--mark); border-radius: 999px; padding: 7px 15px 7px 11px;
    cursor: pointer; touch-action: manipulation; }
  .m-play svg { width: 18px; height: 18px; display: block; }
  .m-play .p-stop, .m-play.on .p-go { display: none; }
  .m-play.on .p-stop { display: inline; }
  .m-play:focus-visible { outline: 2px solid var(--mark); outline-offset: 2px; }
  .m-call small { color: var(--ink-soft); font-size: .78em; line-height: 1.3; }
  /* Fixing a wrong bird (screens at home only) */
  .fix { margin-top: calc(var(--u) * 1.1); border-top: 1px solid var(--rule); padding-top: calc(var(--u) * .8); }
  .fix[hidden], .fix-box[hidden] { display: none; }
  .fix button { font: inherit; font-size: .9em; cursor: pointer; touch-action: manipulation; border-radius: 999px; }
  .fix-open { background: none; border: 1px solid var(--rule); color: var(--ink-soft); padding: 6px 14px; }
  .fix-open[aria-expanded="true"] { color: var(--ink); border-color: var(--ink-soft); }
  .fix-h { margin: calc(var(--u) * .7) 0 0; font-size: .85em; color: var(--ink-soft); line-height: 1.35; }
  .fix-list { list-style: none; margin: calc(var(--u) * .6) 0 0; padding: 0; max-height: 38vh; overflow: auto;
    border-top: 1px solid var(--rule); }
  .fix-list li { display: grid; grid-template-columns: 40px 1fr auto; align-items: center; gap: 10px;
    padding: 6px 2px; border-bottom: 1px solid var(--rule); }
  .fix-list li.off .fx-t { text-decoration: line-through; color: var(--ink-soft); }
  .fx-play { width: 36px; height: 36px; border-radius: 50% !important; border: 1px solid var(--mark);
    background: none; color: var(--mark); display: grid; place-items: center; padding: 0; }
  .fx-play svg { width: 16px; height: 16px; }
  .fx-play .p-stop, .fx-play.on .p-go { display: none; }
  .fx-play.on .p-stop { display: inline; }
  .fx-play[disabled] { opacity: .3; cursor: default; }
  .fx-t b { font-weight: 600; }
  .fx-t span { color: var(--ink-soft); font-size: .88em; margin-left: 8px; }
  .fx-mark { background: none; border: 1px solid var(--rule); color: var(--ink); padding: 5px 12px; white-space: nowrap; }
  .fix-list li.off .fx-mark { border-color: var(--mark); color: var(--mark); }
  .fix-all { display: flex; flex-wrap: wrap; gap: 8px; margin-top: calc(var(--u) * .7); }
  .fix-all button { background: var(--mark); border: 1px solid var(--mark); color: #faf8f2; padding: 6px 14px; }
  .fix-all button.quiet { background: none; color: var(--ink-soft); border-color: var(--rule); }
  .fix-all button.armed { background: #8a3b2f; border-color: #8a3b2f; color: #faf8f2; }
  .fix-all button[hidden] { display: none; }
  .fix-msg { margin: calc(var(--u) * .5) 0 0; font-size: .85em; color: var(--ink-soft); min-height: 1.2em; }
  .mstage .phart { width: min(360px, 62vw); height: auto; aspect-ratio: 560 / 440; }
  .empty { position: absolute; inset: 0; display: grid; place-content: center;
    text-align: center; gap: calc(var(--u) * .5); }
  .empty p { margin: 0; }
  .empty .big { font-size: calc(var(--u) * 1.9); font-weight: 500; }
  .empty .small { color: var(--ink-soft); }
  .empty svg { margin: 0 auto calc(var(--u) * .6); width: calc(var(--u) * 9); height: auto; }
  .foot { display: grid; grid-template-columns: 1fr auto 1fr; align-items: center;
    margin: 0 calc(var(--u) * 1.8); padding: 0 0 4px;
    font-size: .86em; color: var(--ink-soft); height: 44px; }
  .foot p { margin: 0; }
  .foot > * { min-width: 0; }
  .also { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .also i { font-style: italic; }
  .upd { text-align: right; white-space: nowrap; }
  .dots { display: flex; gap: 2px; }
  .hint { font-size: .92em; color: var(--ink-soft); white-space: nowrap; }
  .dot { width: 28px; height: 28px; background: none; border: 0; padding: 0;
    cursor: pointer; display: grid; place-items: center; border-radius: 50%; }
  .dot::before { content: ""; width: 7px; height: 7px; border-radius: 50%;
    background: var(--rule); transition: background .3s; }
  .dot.on::before { background: var(--mark); }
  /* About and credits: a faint (i) at the end of the footer, and its small note */
  .ibtn { flex: none; width: 22px; height: 22px; padding: 0; border: 0; background: none; display: grid; place-items: center;
    color: var(--ink-soft); opacity: .35; cursor: pointer; touch-action: manipulation; transition: opacity .2s; }
  .ibtn svg { display: block; width: 16px; height: 16px; }
  .ibtn:hover, .ibtn:focus-visible, .ibtn[aria-expanded="true"] { opacity: .8; }
  .credits { position: fixed; right: calc(var(--u) * 1.8); bottom: calc(52px + env(safe-area-inset-bottom)); z-index: 16;
    width: min(300px, calc(100vw - var(--u) * 3.6)); background: var(--card); border: 1px solid var(--card-edge);
    border-radius: 6px; padding: 9px 12px; box-shadow: 0 10px 28px rgba(35, 43, 49, .22);
    font-size: 12.5px; line-height: 1.45; color: var(--ink-soft); display: none; }
  .credits.open { display: block; }
  .credits p { margin: 0; }
  .credits p + p { margin-top: 3px; }
  .credits a { color: inherit; }
  /* Music: the note button and Spotify's player panel */
  .foot-r { display: flex; justify-content: flex-end; align-items: center; gap: calc(var(--u) * .7); min-width: 0; }
  .mbtn { position: relative; flex: none; width: 32px; height: 32px; padding: 0; display: grid;
    place-items: center; border: 1px solid var(--rule); border-radius: 50%; background: none;
    color: var(--ink-soft); cursor: pointer; opacity: .7; touch-action: manipulation;
    transition: opacity .2s, color .2s, border-color .2s; }
  .mbtn svg { display: block; width: 18px; height: 18px; }
  .mbtn:hover, .mbtn[aria-expanded="true"], body.music-on #mbtn { opacity: 1; color: var(--mark); border-color: var(--mark); }
  body.music-on #mbtn::after { content: ""; position: absolute; top: -2px; right: -2px; width: 9px; height: 9px;
    border-radius: 50%; background: var(--mark); box-shadow: 0 0 0 2px var(--paper); }
  .mbtn:focus-visible, .m-x:focus-visible, .chip button:focus-visible, .m-add button:focus-visible,
  .m-add input:focus-visible, .m-stop:focus-visible { outline: 2px solid var(--mark); outline-offset: 2px; }
  html.nomusic #mbtn, html.nomusic .music { display: none !important; }
  .vbtn .v-off, .vbtn.off .v-on { display: none; }
  .vbtn.off .v-off { display: inline; }
  .vbtn:not(.off) { opacity: 1; color: var(--mark); border-color: var(--mark); }
  .vbtn.wait::after { content: ""; position: absolute; top: -2px; right: -2px; width: 9px; height: 9px;
    border-radius: 50%; background: var(--mark); box-shadow: 0 0 0 2px var(--paper); }
  @media (prefers-reduced-motion: no-preference) { .vbtn.wait::after { animation: v-wait 2.4s ease-in-out infinite; } }
  @keyframes v-wait { 50% { opacity: .25; } }
  .vbtn:focus-visible { outline: 2px solid var(--mark); outline-offset: 2px; }
  /* Today / This hour */
  .view { display: inline-flex; padding: 2px; gap: 2px; border: 1px solid var(--rule); border-radius: 999px;
    justify-self: start; }
  .view button { font: inherit; font-size: .95em; color: var(--ink-soft); background: none; border: 0;
    border-radius: 999px; padding: 5px 12px; cursor: pointer; touch-action: manipulation; white-space: nowrap; }
  .view button[aria-pressed="true"] { background: var(--mark); color: #faf8f2; }
  .view button:focus-visible { outline: 2px solid var(--mark); outline-offset: 2px; }
  /* Listening: is BirdNET using the backyard mic? */
  .lbtn { display: inline-flex; align-items: center; gap: 7px; flex: none; font: inherit; color: var(--ink-soft);
    background: none; border: 1px solid var(--rule); border-radius: 999px; padding: 5px 11px 5px 9px;
    cursor: pointer; touch-action: manipulation; white-space: nowrap; }
  .lbtn[hidden] { display: none; }
  .lbtn i { width: 9px; height: 9px; border-radius: 50%; border: 2px solid var(--ink-soft); flex: none; }
  .lbtn.on { color: var(--mark); border-color: var(--mark); }
  .lbtn.on i { background: var(--mark); border-color: var(--mark); }
  .lbtn.nv { color: #faf8f2; background: var(--mark); border-color: var(--mark); padding: 5px 12px; }
  .lbtn.starting i, .lbtn.stopping i { border-color: var(--mark); border-right-color: transparent; }
  @media (prefers-reduced-motion: no-preference) {
    .lbtn.on i { animation: l-live 2.6s ease-in-out infinite; }
    .lbtn.starting i, .lbtn.stopping i { animation: l-spin 1s linear infinite; }
  }
  @keyframes l-live { 0%, 100% { box-shadow: 0 0 0 0 rgba(61, 106, 138, .45); } 50% { box-shadow: 0 0 0 5px rgba(61, 106, 138, 0); } }
  @keyframes l-spin { to { transform: rotate(360deg); } }
  .lbtn:focus-visible, .l-go:focus-visible, .l-x:focus-visible { outline: 2px solid var(--mark); outline-offset: 2px; }
  .lpanel { position: fixed; right: calc(var(--u) * 1.8); bottom: calc(52px + env(safe-area-inset-bottom)); z-index: 16;
    width: min(340px, calc(100vw - var(--u) * 3.6)); background: var(--card); border: 1px solid var(--card-edge);
    border-radius: 6px; padding: 12px 14px 14px; box-shadow: 0 12px 34px rgba(35, 43, 49, .3); color: var(--ink);
    visibility: hidden; opacity: 0; transform: translateY(10px);
    transition: opacity .25s ease, transform .25s ease, visibility 0s linear .25s; }
  .lpanel.open { visibility: visible; opacity: 1; transform: none; transition: opacity .25s ease, transform .25s ease; }
  .lpanel h3 { margin: 0 0 6px; font-size: 1.15em; font-weight: 600; display: flex; align-items: center; gap: 8px; }
  .lpanel h3 span { flex: 1; }
  .lpanel p { margin: 0; color: var(--ink-soft); line-height: 1.4; }
  .l-x { width: 32px; height: 32px; margin: -6px -8px -6px 0; padding: 0; background: none; border: 0;
    border-radius: 50%; color: var(--ink); font-size: 24px; line-height: 1; cursor: pointer; }
  .l-go { margin-top: 12px; font: inherit; font-size: 1em; padding: 9px 16px; border-radius: 999px; cursor: pointer;
    border: 1px solid var(--mark); background: var(--mark); color: #faf8f2; touch-action: manipulation; }
  .l-go.quiet { background: none; color: var(--mark); }
  .l-go[hidden] { display: none; }
  @media (prefers-reduced-motion: reduce) { .lpanel, .lpanel.open { transition: none; } }
  @media (max-width: 620px) {
    .upd, .hint { display: none; }
    .lbtn span { display: none; }
    .lbtn { padding: 8px; }
    .view button { padding: 5px 9px; }
  }
  .music { position: fixed; right: calc(var(--u) * 1.8); bottom: calc(52px + env(safe-area-inset-bottom)); z-index: 15;
    width: min(380px, calc(100vw - var(--u) * 3.6));
    max-height: calc(var(--appH, 100dvh) - 72px - env(safe-area-inset-bottom)); overflow-y: auto;
    background: var(--card); border: 1px solid var(--card-edge); border-radius: 6px;
    padding: 10px 12px 12px; box-shadow: 0 12px 34px rgba(35, 43, 49, .3); color: var(--ink);
    visibility: hidden; opacity: 0; transform: translateY(10px);
    transition: opacity .25s ease, transform .25s ease, visibility 0s linear .25s; }
  .music.open { visibility: visible; opacity: 1; transform: none;
    transition: opacity .25s ease, transform .25s ease; }
  .m-head { display: flex; align-items: baseline; gap: 8px; margin-bottom: 8px; }
  .m-head b { font-weight: 600; font-size: 1.1em; }
  .m-head span { flex: 1; color: var(--ink-soft); font-size: .9em; }
  .m-x { width: 32px; height: 32px; margin: -6px -8px -6px 0; padding: 0; background: none; border: 0;
    border-radius: 50%; color: var(--ink); font-size: 24px; line-height: 1; cursor: pointer; }
  .m-frame iframe { display: block; width: 100%; border: 0; border-radius: 12px; background: rgba(35, 43, 49, .07); }
  .m-note { margin: 8px 0 0; color: var(--ink-soft); font-size: .86em; line-height: 1.35; }
  .m-chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 10px; }
  .chip { display: inline-flex; align-items: stretch; border: 1px solid var(--rule); border-radius: 999px; overflow: hidden; }
  .chip.on { background: var(--mark); border-color: var(--mark); color: #faf8f2; }
  .chip button { background: none; border: 0; color: inherit; font: inherit; font-size: .9em;
    padding: 6px 11px; cursor: pointer; touch-action: manipulation; }
  .chip .c-x { padding-left: 2px; padding-right: 9px; opacity: .7; }
  .m-add { display: flex; gap: 6px; margin-top: 10px; }
  .m-add input { flex: 1; min-width: 0; font: inherit; font-size: 16px; color: var(--ink);
    background: rgba(255, 255, 255, .7); border: 1px solid var(--rule); border-radius: 6px;
    padding: 7px 9px; user-select: text; -webkit-user-select: text; }
  .m-add button, .m-stop { font: inherit; font-size: .92em; color: var(--ink); background: none;
    border: 1px solid var(--rule); border-radius: 6px; padding: 7px 13px; cursor: pointer; touch-action: manipulation; }
  .m-add button { background: var(--mark); border-color: var(--mark); color: #faf8f2; }
  .m-err { margin: 6px 0 0; color: #9a3b2a; font-size: .86em; }
  .m-err:empty { display: none; }
  .m-stop { margin-top: 10px; }
  @media (prefers-reduced-motion: reduce) { .music, .music.open { transition: none; } }
  .modal { position: fixed; inset: 0; display: none; place-items: center;
    background: rgba(35, 43, 49, .46); z-index: 10; }
  .modal.open { display: grid; }
  .card { position: relative; background: var(--card); border: 1px solid var(--card-edge);
    border-radius: 6px; width: min(94vw, 900px); max-height: 94vh; overflow: auto;
    padding: calc(var(--u) * 1.5); display: grid; gap: calc(var(--u) * 1.4);
    grid-template-columns: minmax(0, 1.3fr) minmax(0, 1fr); align-items: center; }
  @media (max-aspect-ratio: 11/10) { .card { grid-template-columns: minmax(0, 1fr); } }
  .art { text-align: center; }
  .mstage { position: relative; display: inline-block; max-width: 100%; }
  .mstage img.main { display: block; max-width: 100%; max-height: 66vh; width: auto; height: auto; }
  .mstage .layer { position: absolute; height: auto; }
  .mstage.plate::after { content: ""; position: absolute; inset: 0; pointer-events: none;
    box-shadow: inset 0 0 22px 18px var(--plate); }
  .mstage .layer.flick-now { animation: tail-once .7s ease; }
  .mstage .layer.twitch-now { animation: head-once .6s ease; }
  @keyframes tail-once { 0% { transform: rotate(0); } 25% { transform: rotate(-2.5deg); }
    50% { transform: rotate(1.2deg); } 100% { transform: rotate(0); } }
  @keyframes head-once { 0% { transform: rotate(0); } 30% { transform: rotate(-1.6deg); }
    60% { transform: rotate(.5deg); } 100% { transform: rotate(0); } }
  .info h2 { margin: 0; font-size: calc(var(--u) * 2.1); font-weight: 600; line-height: 1.1; }
  .info .sci { margin: calc(var(--u) * .35) 0 0; font-style: italic; color: var(--ink-soft); }
  .info .n { margin: calc(var(--u) * 1.1) 0 0; font-size: 1.12em; font-weight: 600; }
  .info .rng { margin: calc(var(--u) * .2) 0 0; color: var(--ink-soft); }
  .strip { position: relative; height: calc(var(--u) * 2.2); margin-top: calc(var(--u) * 1.1);
    border-bottom: 1px solid var(--rule); }
  .strip i { position: absolute; bottom: 0; width: 2px; height: 100%; margin-left: -1px;
    background: var(--mark); opacity: .62; }
  .strip-l { position: relative; height: calc(var(--u) * 1.4); font-size: .8em; color: var(--ink-soft); }
  .strip-l span { position: absolute; top: calc(var(--u) * .25); transform: translateX(-50%); }
  .strip-t { margin: calc(var(--u) * .1) 0 0; font-size: .8em; color: var(--ink-soft); }
  .close { position: absolute; top: calc(var(--u) * .4); right: calc(var(--u) * .4);
    width: 44px; height: 44px; background: none; border: 0; cursor: pointer;
    font-size: calc(var(--u) * 2.2); line-height: 1; color: var(--ink); border-radius: 50%; z-index: 3; }
  .dim { position: fixed; inset: 0; background: #0d1118; opacity: 0;
    transition: opacity 3s; pointer-events: none; z-index: 20; }
  body.night .dim { opacity: .72; }
  /* Full-screen card for a new bird: the plate, its name, and a fun fact */
  .hero { position: fixed; inset: 0; z-index: 40; display: none; opacity: 0; cursor: pointer;
    overflow: hidden; color: var(--ink); user-select: none; -webkit-user-select: none;
    background: radial-gradient(ellipse 58% 64% at 33% 50%, rgba(255, 255, 255, .62),
      rgba(255, 255, 255, 0) 72%), var(--card);
    transition: opacity .6s ease; }
  .hero.on { display: grid; grid-template-columns: minmax(0, 1.2fr) minmax(0, 1fr);
    align-items: center; column-gap: 4.5vmin;
    padding: max(6vmin, env(safe-area-inset-top)) max(7vmin, env(safe-area-inset-right))
      max(8vmin, env(safe-area-inset-bottom)) max(5vmin, env(safe-area-inset-left)); }
  .hero.in { opacity: 1; }
  .h-art { position: relative; display: grid; place-items: center; min-width: 0; min-height: 0; }
  .h-stage { position: relative; display: inline-block; max-width: 100%; }
  .h-stage img.main { display: block; width: auto; height: auto; max-width: 100%;
    max-height: calc(72vh * var(--hs, 1)); }
  .h-stage .layer { position: absolute; height: auto; }
  .h-stage.plate::after { content: ""; position: absolute; inset: 0; pointer-events: none;
    box-shadow: inset 0 0 22px 18px var(--plate); }
  .h-stage .layer.flick-now { animation: tail-once .7s ease; }
  .h-stage .layer.twitch-now { animation: head-once .6s ease; }
  .h-stage .phart { width: calc(min(46vw, 60vh) * var(--hs, 1)); height: auto; aspect-ratio: 560 / 440; }
  .h-stamp { position: absolute; left: max(4.5vmin, env(safe-area-inset-left));
    top: max(5vmin, env(safe-area-inset-top)); margin: 0; z-index: 2; transform: rotate(-5deg);
    font-weight: 700; font-size: clamp(14px, 2.7vmin, 36px); line-height: 1; letter-spacing: .015em;
    padding: .5em 1em .55em; color: var(--mark); border: .17em solid var(--mark); border-radius: .4em;
    outline: .06em solid var(--mark); outline-offset: -.5em; opacity: .94; white-space: nowrap; }
  .hero.life .h-stamp { background: var(--mark); color: #faf8f2; outline-color: #faf8f2; }
  .h-text { min-width: 0; }
  .h-text h2 { margin: 0; font-family: "Iowan Old Style", "Palatino Linotype", Palatino, "Book Antiqua",
      Georgia, serif; font-weight: 600; font-size: calc(clamp(30px, 8.2vmin, 124px) * var(--hs, 1)); line-height: 1.03;
    letter-spacing: -.012em; text-wrap: balance; }
  .h-sci { margin: .45em 0 0; font-family: "Iowan Old Style", "Palatino Linotype", Palatino,
      "Book Antiqua", Georgia, serif; font-style: italic; font-size: calc(clamp(16px, 3vmin, 40px) * var(--hs, 1));
    color: var(--ink-soft); }
  .h-fact { margin: 1.15em 0 0; padding-top: .95em; border-top: 1px solid var(--rule); max-width: 25em;
    font-family: "Iowan Old Style", "Palatino Linotype", Palatino, "Book Antiqua", Georgia, serif;
    font-size: calc(clamp(17px, 3.4vmin, 46px) * var(--hs, 1)); line-height: 1.42; text-wrap: pretty; }
  .h-fact:empty { display: none; }
  .h-meta { margin: 1.2em 0 0; font-size: calc(clamp(13px, 2.1vmin, 28px) * var(--hs, 1)); color: var(--ink-soft); }
  .h-close { position: absolute; top: 1.6vmin; right: 2vmin; width: 48px; height: 48px; background: none;
    border: 0; cursor: pointer; font-size: 30px; line-height: 1; color: var(--ink-soft); border-radius: 50%; }
  .h-close:focus-visible { outline: 2px solid var(--mark); outline-offset: 2px; }
  .h-hint { position: absolute; right: 3vmin; bottom: 2.4vmin; margin: 0; font-size: clamp(12px, 1.8vmin, 22px);
    color: var(--ink-soft); transition: opacity 1.5s; }
  .h-hint.quiet { opacity: 0; }
  .h-time { position: absolute; left: 0; bottom: 0; width: 100%; height: max(4px, .75vmin);
    background: var(--mark); opacity: .55; transform-origin: left center; }
  /* Tall or nearly square screens (phones, a tablet upright): picture above, text below */
  @media (max-aspect-ratio: 23/20) {
    .hero.on { grid-template-columns: minmax(0, 1fr); grid-template-rows: auto auto;
      row-gap: 5vmin; align-content: center; align-items: center;
      padding: max(8vmin, env(safe-area-inset-top)) 7vmin max(9vmin, env(safe-area-inset-bottom)); }
    .h-stage img.main { max-height: calc(40vh * var(--hs, 1)); }
    .h-stage .phart { width: calc(min(70vw, 34vh) * var(--hs, 1)); }
    .h-stamp { font-size: clamp(14px, 3.6vmin, 30px); }
    .h-text h2 { font-size: calc(clamp(28px, min(9.6vmin, 5vh), 84px) * var(--hs, 1)); }
    .h-sci { font-size: calc(clamp(15px, min(3.8vmin, 2.3vh), 34px) * var(--hs, 1)); }
    .h-fact { font-size: calc(clamp(16px, min(4.4vmin, 2.5vh), 38px) * var(--hs, 1)); }
    .h-meta { font-size: calc(clamp(12px, min(3.2vmin, 1.9vh), 24px) * var(--hs, 1)); }
  }
  @media (prefers-reduced-motion: no-preference) {
    .hero.in .h-stage { animation: h-rise 1.2s cubic-bezier(.2, .8, .2, 1) .1s both; }
    .hero.in .h-text h2 { animation: h-up .9s cubic-bezier(.2, .8, .2, 1) .5s both; }
    .hero.in .h-sci { animation: h-up .9s ease .68s both; }
    .hero.in .h-fact { animation: h-up 1s ease 1.05s both; }
    .hero.in .h-meta { animation: h-up 1s ease 1.5s both; }
    .hero.in .h-stamp { animation: h-stamp .55s cubic-bezier(.3, 1.5, .5, 1) 1s both; }
  }
  @keyframes h-rise { from { opacity: 0; transform: translateY(5vmin) scale(.93); }
    to { opacity: 1; transform: none; } }
  @keyframes h-up { from { opacity: 0; transform: translateY(2.2vmin); } to { opacity: 1; transform: none; } }
  @keyframes h-stamp { from { opacity: 0; transform: rotate(-5deg) scale(1.9); }
    55% { opacity: .94; } to { opacity: .94; transform: rotate(-5deg) scale(1); } }
  @media (prefers-reduced-motion: reduce) {
    .hero { transition: opacity .2s; }
    .page { transition: none; } .intro .page.on .bird { animation: none; }
    .stage.swap, .bird.arrive, .bird.arrive img, .bird.arrive .phart { animation: none; }
    .bird.arrive::before { display: none; } .banner { transition: opacity .2s; }
    .mstage .layer { animation: none !important; } .dim { transition: none; }
  }
"""

SCRIPT = r"""
(function () {
  'use strict';
  var D = __DATA__;
  var root = document.documentElement;
  try {
    var tvq = /[?&]tv(?:=([^&#]*))?/.exec(location.search);
    if (tvq) {
      if (tvq[1] === '0' || tvq[1] === 'off') { localStorage.removeItem('bb-tv'); }
      else { localStorage.setItem('bb-tv', '1'); }
    }
    if (localStorage.getItem('bb-tv') === '1') { root.classList.add('tv'); }
  } catch (e) {
    if (/[?&]tv(?![=\w])/.test(location.search)) { root.classList.add('tv'); }
  }
  /* Slideshow: on a big screen (a TV, a wall display) the board rotates through
     pages that each mix big and small birds. ?rotate turns it on anywhere,
     ?rotate=off turns it off, and ?tv turns it on too. The choice is remembered. */
  var ROT = 'auto';
  try {
    var rq = /[?&]rotate(?:=([^&#]*))?/.exec(location.search);
    if (rq) { localStorage.setItem('bb-rot', (rq[1] === '0' || rq[1] === 'off') ? 'off' : 'on'); }
    var rs = localStorage.getItem('bb-rot');
    if (rs === 'on' || rs === 'off') { ROT = rs; }
  } catch (e) {
    if (/[?&]rotate=(0|off)/.test(location.search)) { ROT = 'off'; }
    else if (/[?&]rotate/.test(location.search)) { ROT = 'on'; }
  }
  function wantRotate(n) {
    if (n < 8 || ROT === 'off') { return false; }
    if (ROT === 'on' || root.classList.contains('tv')) { return true; }
    return window.innerWidth >= 1280 && window.innerHeight >= 720;
  }
  var stage = document.getElementById('stage');
  var dotsEl = document.getElementById('dots');
  var modal = document.getElementById('modal');
  var mstage = document.getElementById('mstage');
  var lastTouch = Date.now();
  var pages = [], current = 0, autoTimer = null, tailTimer = null, headTimer = null;
  var reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  /* Live updates come from the board server on the PC; a page opened straight
     from the file asks the server on this PC (localhost). */
  var API = location.protocol === 'file:' ? 'http://localhost:8099' : '';
  var LIVE_URL = API + '/api/today';
  var liveOK = false, liveFails = 0, liveOff = 0, arriveSet = {}, bannerTimer = null;
  var loadedAt = Date.now();
  function absImg(u) { return (!u || /^(data:|https?:)/.test(u)) ? u : API + '/' + u.replace(/^\/+/, ''); }
  function $(id) { return document.getElementById(id); }
  function rnd(str) {
    var x = 2166136261;
    for (var i = 0; i < str.length; i++) { x = Math.imul(x ^ str.charCodeAt(i), 16777619); }
    return (x >>> 0) / 4294967295;
  }
  function unit() {
    return Math.max(11, Math.min(17, Math.min(window.innerWidth, window.innerHeight) * 0.0205));
  }
  function timesWord(n) { return n === 1 ? 'once' : n + ' times'; }
  D.birds.forEach(function (b) { b.count = 'heard ' + timesWord(b.n); });

  /* Interleave big and small so every row and page gets a mix of sizes. */
  function order(list) {
    var s = list.slice().sort(function (a, b) { return b.cm - a.cm; });
    var out = [], i = 0, j = s.length - 1;
    while (i <= j) { out.push(s[i++]); if (i <= j) { out.push(s[j--]); } }
    return out;
  }
  /* Deal the birds out to P pages in a snake (biggest first, then back the other
     way), so every page gets the same spread of big, middle and small birds. */
  function deal(list, P) {
    var s = list.slice().sort(function (a, b) { return b.cm - a.cm; }), out = [];
    for (var k = 0; k < P; k++) { out.push([]); }
    s.forEach(function (b, i) {
      var r = Math.floor(i / P), c = i % P;
      out[r % 2 ? P - 1 - c : c].push(b);
    });
    return out.map(order);
  }
  /* Split the birds into P slides of similar-sized birds (the biggest together,
     the smallest together), about the same number on each. */
  function bySizeChunks(list, P) {
    var s = list.slice().sort(function (a, b) { return b.cm - a.cm; }), out = [], i = 0;
    for (var k = 0; k < P; k++) {
      var take = Math.round((s.length - i) / (P - k));
      out.push(order(s.slice(i, i + take))); i += take;
    }
    return out;
  }

  /* Lay the birds out in rows at scale s (px of bird length per cm^0.8). */
  var cvs = document.createElement('canvas').getContext('2d');
  function textW(txt, weight, px) {
    cvs.font = weight + ' ' + px + 'px ' + getComputedStyle(document.body).fontFamily;
    return cvs.measureText(txt).width;
  }
  /* Caption modes: 2 = name and count, 1 = name only, 0 = none (tap for details). */
  var CAPH = [0.5, 2.3, 3.5];
  var TW = {};
  function capWidth(b, U, mm) {
    var k = mm + '|' + U + '|' + b.name + '|' + b.count;
    if (k in TW) { return TW[k]; }
    var v = 0;
    if (mm === 2) {
      v = Math.max(textW(b.name, 600, U), textW(b.ph ? 'no picture yet' : b.count, 400, U * 0.88)) + U * 0.5;
    } else if (mm === 1) {
      v = textW(b.name, 600, U * 0.86) + U * 0.4;
    }
    return (TW[k] = v);
  }
  function itemFor(b, s, U, mode, grow) {
    var L = s * Math.pow(b.cm, 0.8) * (grow || 1), f = L / b.len;
    var w = b.w * f, h = b.h * f;
    var mm = (b.ph && mode < 1) ? 1 : mode;   /* a blank card always shows its name */
    var capW = capWidth(b, U, mm), capH = U * CAPH[mm];
    return { b: b, w: w, h: h, bw: Math.max(w, capW), bh: h + capH, capW: capW, capH: capH,
             grow: grow || 1, U: U };
  }
  function pack(list, s, AW, AH, U, mode) {
    var capH = U * CAPH[mode], gx = U * (mode ? 1.7 : 1.1), gy = U * (mode ? 0.9 : 0.6);
    var items = list.map(function (b) { return itemFor(b, s, U, mode); });
    var rows = [], row = { items: [], w: 0, h: 0 };
    items.forEach(function (it) {
      var add = (row.items.length ? gx : 0) + it.bw;
      if (row.items.length && row.w + add > AW) {
        rows.push(row); row = { items: [], w: 0, h: 0 }; add = it.bw;
      }
      row.items.push(it); row.w += add; row.h = Math.max(row.h, it.bh);
    });
    rows.push(row);
    var H = rows.reduce(function (a, r) { return a + r.h; }, 0) + gy * (rows.length - 1);
    /* No single bird may dominate. On a tall, narrow screen (phone) the width
       limit is relaxed: there is height to spare and rows only hold a few birds. */
    var wcap = AW < AH ? 0.82 : 0.55;
    var sizeOk = items.every(function (it) { return it.h <= AH * 0.62 && it.w <= AW * wcap; });
    var fitOk = H <= AH && rows.every(function (r) { return r.w <= AW + 0.5; });
    var sky = skyline(items, AW, AH, gx, gy);
    return { rows: rows, H: H, gx: gx, gy: gy, sky: sizeOk && sky.ok ? sky : null,
             ok: sizeOk && (fitOk || sky.ok) };
  }
  /* Fill the screen like a field-guide plate instead of strict rows: tallest
     birds first, each dropped into the highest open spot (lowest skyline) that
     it fits, so short birds tuck in beside tall ones instead of leaving a gap
     the height of a goose. Similar sizes end up next to each other. */
  function skyline(items, AW, AH, gx, gy) {
    var step = Math.max(3, AW / 180), cols = Math.max(1, Math.floor((AW + gx) / step)),
        sk = new Array(cols).fill(0), placed = [], right = 0;
    var ord = items.slice().sort(function (a, b) { return (b.bh - a.bh) || (b.bw - a.bw); });
    for (var i = 0; i < ord.length; i++) {
      var it = ord[i], need = Math.ceil((it.bw + gx) / step);
      if (it.bw > AW + 0.5) { return { ok: false }; }
      need = Math.min(need, cols);
      var bestY = Infinity, bestC = 0;
      for (var c = 0; c + need <= cols; c++) {
        var y = 0;
        for (var k = c; k < c + need; k++) { if (sk[k] > y) { y = sk[k]; } }
        if (y < bestY - 0.5) { bestY = y; bestC = c; }
      }
      if (bestY + it.bh > AH + 0.5) { return { ok: false }; }
      for (var k2 = bestC; k2 < bestC + need; k2++) { sk[k2] = bestY + it.bh + gy; }
      placed.push({ it: it, x: bestC * step, y: bestY });
      right = Math.max(right, bestC * step + it.bw);
    }
    var H = 0;
    placed.forEach(function (p) { H = Math.max(H, p.y + p.it.bh); });
    return { ok: true, placed: placed, W: right, H: H };
  }
  /* ---- Plate packing: birds fitted together by their outlines ----
     Every picture comes with its outline (plates.json "mask": a coarse grid of
     the cells that hold the bird and its perch). The page becomes a grid of small
     cells. Birds go in biggest first, each into the highest open spot where its
     outline (and its name underneath) touches nothing already placed, so a
     warbler can sit in the space above a crow's branch or under a jay's tail.
     The whole plate is then drawn as big as it will still fit, every bird is
     allowed to grow a little into whatever room is left around it, and the
     plate is spread out to fill the screen edge to edge. ?plate=off goes back
     to the plain rectangles (for comparing). */
  var PLATE_ON = !/[?&]plate=off/.test(location.search);
  /* Air between birds (in units of the text size) and how much a bird may grow
     into spare room. ?gap= and ?grow= try other values on one screen. */
  /* PLATE_INK: at most this share of a slide is covered by the birds themselves
     (beaks, feathers and perches; not the paper between). More looks crowded, less
     leaves gaps; whatever room is left is shared out evenly between the birds. */
  var PLATE_GAP = 1.8, PLATE_GROW = 1.12, PLATE_INK = 0.27;
  (function () {
    var m = /[?&]gap=([0-9.]+)/.exec(location.search), n = /[?&]grow=([0-9.]+)/.exec(location.search),
        k = /[?&]ink=([0-9.]+)/.exec(location.search);
    if (m) { PLATE_GAP = Math.max(0.2, Math.min(4, +m[1])); }
    if (n) { PLATE_GROW = Math.max(1, Math.min(1.4, +n[1])); }
    if (k) { PLATE_INK = Math.max(0.1, Math.min(0.8, +k[1])); }
  })();
  /* How much of its picture box a bird fills (from its outline). */
  var FILLS = {};
  function fillOf(b) {
    var k = b.key || b.name;
    if (k in FILLS) { return FILLS[k]; }
    var m = maskOf(b), v = 0.55;
    if (m) { var on = 0; for (var i = 0; i < m.bits.length; i++) { on += m.bits[i]; } v = on / m.bits.length; }
    return (FILLS[k] = v);
  }
  /* The scale at which the birds would cover PLATE_INK of the slide. */
  function inkScale(list, AW, AH) {
    var a = 0;
    list.forEach(function (b) {
      var f = Math.pow(b.cm, 0.8) / b.len;
      a += fillOf(b) * b.w * f * b.h * f;
    });
    return a > 0 ? Math.sqrt(PLATE_INK * AW * AH / a) : Infinity;
  }
  var MASKS = {};
  function maskOf(b) {
    var k = b.key || b.name;
    if (k in MASKS) { return MASKS[k]; }
    var m = null;
    try {
      if (b.mask && b.mask.b) {
        var raw = atob(b.mask.b), C = b.mask.c, R = b.mask.r, bits = new Uint8Array(C * R);
        for (var i = 0; i < C * R; i++) { bits[i] = (raw.charCodeAt(i >> 3) >> (7 - (i & 7))) & 1; }
        m = { C: C, R: R, bits: bits };
      }
    } catch (e) { m = null; }
    return (MASKS[k] = m);
  }
  /* One bird as page cells: its outline, its name box, plus pad cells of air all
     round. Returns the shape in 32 pre-shifted copies so a position test is a few
     word-wide ANDs per row. */
  function shapeOf(it, g, pad, halo) {
    /* A name keeps a little extra air below and beside it, so it reads as
       belonging to the bird above it and not to a neighbour tucked underneath. */
    var below = it.capW > 0 ? it.U * 1.1 : 0, side = it.capW > 0 ? it.U * 0.4 : 0;
    var cols = Math.max(1, Math.ceil(it.bw / g)), rows = Math.max(1, Math.ceil((it.bh + below) / g));
    var m = maskOf(it.b), ix = (it.bw - it.w) / 2, cx = (it.bw - it.capW) / 2;
    var occ = new Uint8Array(rows * cols);
    for (var r = 0; r < rows; r++) {
      var y0 = r * g, y1 = y0 + g;
      for (var c = 0; c < cols; c++) {
        var x0 = c * g, x1 = x0 + g, on = 0;
        if (y0 < it.h && x1 > ix && x0 < ix + it.w) {
          if (!m) { on = 1; }
          else {
            var mc0 = Math.max(0, Math.floor((x0 - ix) / it.w * m.C)),
                mc1 = Math.min(m.C - 1, Math.ceil((x1 - ix) / it.w * m.C) - 1),
                mr0 = Math.max(0, Math.floor(y0 / it.h * m.R)),
                mr1 = Math.min(m.R - 1, Math.ceil(Math.min(y1, it.h) / it.h * m.R) - 1);
            for (var a = mr0; a <= mr1 && !on; a++) {
              for (var bq = mc0; bq <= mc1; bq++) { if (m.bits[a * m.C + bq]) { on = 1; break; } }
            }
          }
        }
        if (!on && it.capW > 0 && y1 > it.h && y0 < it.h + it.capH + below &&
            x1 > cx - side && x0 < cx + it.capW + side) { on = 1; }
        occ[r * cols + c] = on;
      }
    }
    /* What goes on the page is the outline grown by pad cells of air; what is
       tested against the page is the bare outline, so birds keep pad cells apart. */
    if (halo) { pad = pad + halo; }
    var R2 = rows + 2 * pad, C2 = cols + 2 * pad, dil = new Uint8Array(R2 * C2), raw = new Uint8Array(R2 * C2);
    for (var r2 = 0; r2 < rows; r2++) {
      for (var c2 = 0; c2 < cols; c2++) {
        if (!occ[r2 * cols + c2]) { continue; }
        raw[(r2 + pad) * C2 + c2 + pad] = 1;
        for (var dy = 0; dy <= 2 * pad; dy++) {
          for (var dx = 0; dx <= 2 * pad; dx++) { dil[(r2 + dy) * C2 + c2 + dx] = 1; }
        }
      }
    }
    var pw = Math.ceil((C2 + 31) / 32);
    function shifted(cells) {
      var base = new Uint32Array(R2 * pw), out = [base];
      for (var r3 = 0; r3 < R2; r3++) {
        for (var c3 = 0; c3 < C2; c3++) {
          if (cells[r3 * C2 + c3]) { base[r3 * pw + (c3 >> 5)] |= (1 << (c3 & 31)); }
        }
      }
      for (var sh = 1; sh < 32; sh++) {
        var S = new Uint32Array(R2 * pw);
        for (var r4 = 0; r4 < R2; r4++) {
          var o = r4 * pw;
          for (var w = pw - 1; w >= 0; w--) {
            S[o + w] = (base[o + w] << sh) | (w > 0 ? (base[o + w - 1] >>> (32 - sh)) : 0);
          }
        }
        out.push(S);
      }
      return out;
    }
    if (halo) { return { R: R2, C: C2, pw: pw, sh: shifted(dil), cols: cols, rows: rows }; }
    return { R: R2, C: C2, pw: pw, sh: shifted(dil), tsh: shifted(raw), cols: cols, rows: rows };
  }
  function Grid(W, H) { this.W = W; this.H = H; this.ww = Math.ceil(W / 32) + 2; this.a = new Uint32Array(this.ww * H); }
  Grid.prototype.fits = function (sp, X, Y) {
    if (X < 0 || Y < 0 || X + sp.C > this.W || Y + sp.R > this.H) { return false; }
    var S = sp.tsh[X & 31], wx = X >> 5, a = this.a, ww = this.ww, pw = sp.pw;
    for (var r = 0; r < sp.R; r++) {
      var base = (Y + r) * ww + wx, sr = r * pw;
      for (var w = 0; w < pw; w++) { if (a[base + w] & S[sr + w]) { return false; } }
    }
    return true;
  };
  Grid.prototype.put = function (sp, X, Y, on) {
    var S = sp.sh[X & 31], wx = X >> 5, a = this.a, ww = this.ww, pw = sp.pw;
    for (var r = 0; r < sp.R; r++) {
      var base = (Y + r) * ww + wx, sr = r * pw;
      for (var w = 0; w < pw; w++) { a[base + w] = on ? (a[base + w] | S[sr + w]) : (a[base + w] & ~S[sr + w]); }
    }
  };
  function popc(v) {
    v = v - ((v >>> 1) & 0x55555555);
    v = (v & 0x33333333) + ((v >>> 2) & 0x33333333);
    return (((v + (v >>> 4)) & 0x0F0F0F0F) * 0x01010101) >>> 24;
  }
  /* How many cells of a halo touch what is already on the grid. */
  Grid.prototype.touch = function (sp, X, Y) {
    var S = sp.sh[X & 31], wx = X >> 5, a = this.a, ww = this.ww, pw = sp.pw, n = 0;
    for (var r = 0; r < sp.R; r++) {
      var base = (Y + r) * ww + wx, sr = r * pw;
      for (var w = 0; w < pw; w++) { var v = a[base + w] & S[sr + w]; if (v) { n += popc(v); } }
    }
    return n;
  };
  /* The highest spot (then the one nearest the middle) where the shape fits. */
  function bestSpot(G, sp) {
    var bestY = Infinity, bestX = -1, mid = (G.W - sp.C) / 2;
    for (var X = 0; X + sp.C <= G.W; X++) {
      var lim = Math.min(G.H - sp.R, bestY);
      for (var Y = 0; Y <= lim; Y++) {
        if (G.fits(sp, X, Y)) {
          if (Y < bestY || (Y === bestY && Math.abs(X - mid) < Math.abs(bestX - mid))) { bestY = Y; bestX = X; }
          break;
        }
      }
    }
    return bestX < 0 ? null : { X: bestX, Y: bestY };
  }
  function plateTry(list, s, ctx, sorter) {
    var items = list.map(function (b) { return itemFor(b, s, ctx.U, ctx.mode); });
    var wcap = ctx.AW < ctx.AH ? 0.82 : 0.55;
    for (var i = 0; i < items.length; i++) {
      if (items[i].h > ctx.AH * (ctx.hcap || 0.62) || items[i].w > ctx.AW * wcap || items[i].bw > ctx.AW) { return null; }
    }
    items.sort(sorter);
    var G = new Grid(ctx.GW, ctx.GH), placed = [];
    for (var k = 0; k < items.length; k++) {
      var sp = shapeOf(items[k], ctx.g, ctx.pad), at = bestSpot(G, sp);
      if (!at) { return null; }
      G.put(sp, at.X, at.Y, true);
      placed.push({ it: items[k], sp: sp, X: at.X, Y: at.Y });
    }
    return { G: G, placed: placed, s: s, sorter: sorter };
  }
  var BY_AREA = function (a, b) { return (b.w * b.h) - (a.w * a.h); };
  var BY_HEIGHT = function (a, b) { return (b.bh - a.bh) || (b.bw - a.bw); };
  var PLATE_CACHE = {};
  function plateKey(list, AW, AH, U, mode) {
    return [Math.round(AW), Math.round(AH), U, mode].join(',') + ':' + list.map(function (b) { return b.key + b.count; }).join('|');
  }
  /* How big a list of birds can be drawn on one page when fitted by outline. */
  function plateScale(list, AW, AH, U, mode) {
    if (!PLATE_ON || !list.length) { return 0; }
    var k = plateKey(list, AW, AH, U, mode);
    if (k in PLATE_CACHE) { return PLATE_CACHE[k]; }
    var s0 = fitScale(list, AW, AH, U, mode), v = 0;
    if (s0 > 0) {
      var g = Math.max(4, Math.min(AW, AH * 1.6) / 130), pad = Math.max(1, Math.round(U * PLATE_GAP / g));
      var ctx = { AW: AW, AH: AH, U: U, mode: mode, g: g, pad: pad,
                  GW: Math.floor(AW / g) + 2 * pad, GH: Math.floor(AH / g) + 2 * pad };
      var lo = s0 * 0.85, hi = s0 * 2.4;
      if (plateTry(list, lo, ctx, BY_AREA)) {
        for (var i = 0; i < 7; i++) {
          var mid = (lo + hi) / 2;
          if (plateTry(list, mid, ctx, BY_AREA)) { lo = mid; } else { hi = mid; }
        }
        v = lo;
      }
      v = Math.max(v, s0);
    }
    if (v > 0) { v = Math.min(v, inkScale(list, AW, AH)); }
    return (PLATE_CACHE[k] = v);
  }
  function platePack(list, AW, AH, U, mode, s0, roomy) {
    if (!PLATE_ON || !list.length || !(s0 > 0)) { return null; }
    var g = Math.max(4, Math.min(AW, AH * 1.6) / 130), pad = Math.max(1, Math.round(U * PLATE_GAP / g));
    /* On a slideshow slide the tallest bird (the eagle, a heron) may stand a
       little taller, so a slide of big birds grows into two tiers (a cardinal
       tucked under the hawk) instead of one thin row with empty space below. */
    var ctx = { AW: AW, AH: AH, U: U, mode: mode, g: g, pad: pad, hcap: roomy ? 0.74 : 0.62,
                GW: Math.floor(AW / g) + 2 * pad, GH: Math.floor(AH / g) + 2 * pad };
    var best = null;
    [BY_AREA, BY_HEIGHT].forEach(function (sorter) {
      var lo = s0 * 0.85, hi = s0 * 2.4, got = plateTry(list, lo, ctx, sorter);
      if (!got) { return; }
      for (var i = 0; i < 9; i++) {
        var mid = (lo + hi) / 2, t = plateTry(list, mid, ctx, sorter);
        if (t) { lo = mid; got = t; } else { hi = mid; }
      }
      if (!best || got.s > best.s) { best = got; }
    });
    /* Not too crowded: no more than PLATE_INK of the slide covered by birds.
       Both layouts are held to that, so the rows only win when the outlines
       would draw the birds clearly smaller. */
    var sInk = inkScale(list, AW, AH), capped = false;
    if (!best || Math.min(best.s, sInk) < Math.min(s0, sInk) * 0.9) { return null; }
    if (best.s > sInk) {
      var t2 = plateTry(list, sInk, ctx, best.sorter) || plateTry(list, sInk, ctx, best.sorter === BY_AREA ? BY_HEIGHT : BY_AREA);
      if (t2) { best = t2; capped = true; }
    }
    var G = best.G, placed = best.placed;
    /* Let each bird grow into the room around it (a little: sizes stay honest). */
    /* On a slideshow slide that is well short of the crowding limit (a slide of a
       few big birds), the birds may grow a little more into the spare room. */
    var growCap = roomy && sInk / best.s > 1.25 ? Math.min(1.3, sInk / best.s) : PLATE_GROW;
    var GROW = Math.max(1, Math.min(growCap, sInk / best.s));   /* growing never crowds past PLATE_INK */
    /* The page with every bird but one on it. (Air zones of neighbours may
       overlap, so a bird is never lifted off by clearing its cells: that could
       punch holes in a neighbour's air.) */
    function without(q) {
      var G = new Grid(ctx.GW, ctx.GH);
      placed.forEach(function (p) { if (p !== q) { G.put(p.sp, p.X, p.Y, true); } });
      return G;
    }
    function growAll(passes) {
      for (var pass = 0; pass < passes; pass++) {
        placed.slice().sort(function (a, b) { return a.it.w * a.it.h - b.it.w * b.it.h; }).forEach(function (p) {
          if (p.it.grow >= GROW) { return; }
          var next = itemFor(p.it.b, best.s, U, mode, Math.min(GROW, p.it.grow + 0.055));
          if (next.h > AH * Math.max(0.66, ctx.hcap + 0.02) || next.bw > AW) { return; }
          var sp = shapeOf(next, g, pad), G = without(p);
          var cx = p.X + p.sp.C / 2, cy = p.Y + p.sp.R / 2;
          var tries = [[0, 0], [0, -1], [0, 1], [-1, 0], [1, 0], [-1, -1], [1, -1], [-1, 1], [1, 1],
                       [0, -2], [0, 2], [-2, 0], [2, 0]];
          for (var t = 0; t < tries.length; t++) {
            var X = Math.round(cx - sp.C / 2) + tries[t][0], Y = Math.round(cy - sp.R / 2) + tries[t][1];
            if (G.fits(sp, X, Y)) { p.it = next; p.sp = sp; p.X = X; p.Y = Y; break; }
          }
        });
      }
    }
    if (GROW > 1.01) { growAll(4); }
    /* Spread the plate over the whole screen: move the birds apart (sizes stay)
       as far as they will go without touching. */
    function bounds() {
      var x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
      placed.forEach(function (p) {
        x0 = Math.min(x0, p.X + pad); y0 = Math.min(y0, p.Y + pad);
        x1 = Math.max(x1, p.X + pad + p.sp.cols); y1 = Math.max(y1, p.Y + pad + p.sp.rows);
      });
      return { x0: x0, y0: y0, x1: x1, y1: y1 };
    }
    function trySpread(fx, fy) {
      var bb = bounds(), cx = (bb.x0 + bb.x1) / 2, cy = (bb.y0 + bb.y1) / 2;
      var tx = (ctx.GW) / 2 - cx, ty = (ctx.GH) / 2 - cy;
      var G2 = new Grid(ctx.GW, ctx.GH), pos = [];
      for (var i = 0; i < placed.length; i++) {
        var p = placed[i], pcx = p.X + p.sp.C / 2, pcy = p.Y + p.sp.R / 2;
        var X = Math.round(cx + tx + (pcx - cx) * fx - p.sp.C / 2), Y = Math.round(cy + ty + (pcy - cy) * fy - p.sp.R / 2);
        X = Math.max(0, Math.min(ctx.GW - p.sp.C, X)); Y = Math.max(0, Math.min(ctx.GH - p.sp.R, Y));
        if (!G2.fits(p.sp, X, Y)) { return null; }
        G2.put(p.sp, X, Y, true); pos.push([X, Y]);
      }
      return pos;
    }
    var fx = 1, fy = 1, pos = trySpread(1, 1);
    if (pos) {
      var bb0 = bounds(), maxX = Math.min(2.6, (ctx.GW - 2 * pad) / Math.max(1, bb0.x1 - bb0.x0)),
          maxY = Math.min(2.4, (ctx.GH - 2 * pad) / Math.max(1, bb0.y1 - bb0.y0));
      for (var f = maxX; f > 1.001; f -= 0.04) { var q = trySpread(f, 1); if (q) { fx = f; pos = q; break; } }
      for (var f2 = maxY; f2 > 1.001; f2 -= 0.04) { var q2 = trySpread(fx, f2); if (q2) { fy = f2; pos = q2; break; } }
      placed.forEach(function (p, i) { p.X = pos[i][0]; p.Y = pos[i][1]; });
      /* The spread made new room: grow once more into it. */
      if (GROW > 1.01) { growAll(3); }
      evenOut();
    }
    /* Even out the air: each bird in turn takes small steps away from whatever
       crowds it (other birds, and a little the edges of the screen), so the
       space is shared out instead of pooling in one corner. */
    function evenOut() {
      var R = Math.max(2, pad * 2), M = R + 1;
      var edge = new Grid(ctx.GW + 2 * M, ctx.GH + 2 * M);
      for (var y = 0; y < edge.H; y++) {       /* the screen edge counts as half-crowded */
        for (var x = 0; x < edge.W; x++) {
          var inside = x >= M && x < M + ctx.GW && y >= M && y < M + ctx.GH;
          if (!inside && (x + y) % 2 === 0) { edge.a[y * edge.ww + (x >> 5)] |= (1 << (x & 31)); }
        }
      }
      placed.forEach(function (p) { p.halo = shapeOf(p.it, g, pad, R); });
      var steps = [[1, 0], [-1, 0], [0, 1], [0, -1], [1, 1], [1, -1], [-1, 1], [-1, -1],
                   [2, 0], [-2, 0], [0, 2], [0, -2]];
      for (var pass = 0; pass < 10; pass++) {
        var moved = 0;
        placed.forEach(function (p) {
          var G = without(p), SG = new Grid(edge.W, edge.H);
          SG.a.set(edge.a);
          placed.forEach(function (o) { if (o !== p) { SG.put(o.sp, o.X + M, o.Y + M, true); } });
          var bestS = SG.touch(p.halo, p.X + M - R, p.Y + M - R), bx = p.X, by = p.Y;
          for (var i = 0; i < steps.length; i++) {
            var X = p.X + steps[i][0], Y = p.Y + steps[i][1];
            if (!G.fits(p.sp, X, Y)) { continue; }
            var sc = SG.touch(p.halo, X + M - R, Y + M - R);
            if (sc < bestS - 1) { bestS = sc; bx = X; by = Y; }
          }
          if (bx !== p.X || by !== p.Y) { moved++; p.X = bx; p.Y = by; }
        });
        if (!moved) { break; }
      }
    }
    var offX = (AW - (ctx.GW - 2 * pad) * g) / 2, offY = (AH - (ctx.GH - 2 * pad) * g) / 2;
    var rows = placed.slice().sort(function (a, b) { return (a.Y - b.Y) || (a.X - b.X); }).map(function (p) {
      var lx = Math.max(0, Math.min(AW - p.it.bw, (p.X) * g + offX)),
          ly = Math.max(0, Math.min(AH - p.it.bh, (p.Y) * g + offY));
      return { items: [p.it], w: p.it.bw, h: p.it.bh, at: [lx, ly] };
    });
    return { rows: rows, s: best.s };
  }
  function fitScale(list, AW, AH, U, mode) {
    var lo = 0.5, hi = 90;
    if (!pack(list, lo, AW, AH, U, mode).ok) { return 0; }
    for (var i = 0; i < 22; i++) {
      var mid = (lo + hi) / 2;
      if (pack(list, mid, AW, AH, U, mode).ok) { lo = mid; } else { hi = mid; }
    }
    return lo;
  }
  /* Fewest pages where the smallest bird is still comfortably legible. */
  function paginate(list, AW, AH, U) {
    /* Each page is judged by its own smallest bird, so a page of big birds
       (hawk, crow) is not held to the size a kinglet needs to be legible. */
    function needFor(c) {
      var minCm = Math.min.apply(null, c.map(function (b) { return b.cm; }));
      return 0.14 * Math.min(AW, AH) / Math.pow(minCm, 0.8);
    }
    function good(chunks, k) {
      return chunks.every(function (c) {
        var need = needFor(c) * k;
        return Math.min(Math.max(fitScale(c, AW, AH, U, 2), plateScale(c, AW, AH, U, 2)),
                        PLATE_ON ? inkScale(c, AW, AH) : Infinity) >= need;
      });
    }
    for (var p = 1; p <= list.length; p++) {
      /* Preferred: slides of similar-sized birds, so the little ones are
         together and drawn big instead of shrunk beside a hawk. */
      var runs = bySizeChunks(list, p);
      if (good(runs, 1) || p === list.length) { return runs; }
      /* Otherwise a mix of sizes on every slide. */
      var chunks = deal(list, p);
      if (good(chunks, 0.75)) { return chunks; }
    }
    return [list];
  }
  /* The slideshow for a big screen. If everything fits on one or two slides with
     even the smallest bird drawn big, do that. Otherwise put birds of a similar
     size together, so each slide is blown up as large as it will go: the little
     birds are big on their own slide and the eagle is not what sets their size. */
  function rotatePlan(list, AW, AH, U) {
    var need = 0.2 * Math.min(AW, AH);
    var sorted = list.slice().sort(function (a, b) { return b.cm - a.cm; });
    var n = sorted.length, memo = {};
    /* How one slide of birds sorted[i..j) comes out: the scale it gets, whether
       its smallest bird is still big enough, and how much of the slide is bird
       (PLATE_INK is the most a slide is ever filled). */
    function slide(i, j) {
      var key = i + ':' + j;
      if (memo[key]) { return memo[key]; }
      var c = sorted.slice(i, j);
      var minCm = Math.min.apply(null, c.map(function (b) { return b.cm; }));
      var geo = Math.max(fitScale(c, AW, AH, U, 2), plateScale(c, AW, AH, U, 2));
      var ink = PLATE_ON ? inkScale(c, AW, AH) : Infinity, s = Math.min(geo, ink);
      var fill = isFinite(ink) ? PLATE_INK * Math.min(1, Math.pow(s / ink, 2)) : 0;
      return (memo[key] = { ok: s >= need / Math.pow(minCm, 0.8), fill: fill });
    }
    /* Splits of the size-sorted birds into P slides: the even split, and its
       boundaries nudged a few birds either way, so a slide of big birds (which
       fill a slide quickly) can take more of them and leave no empty half. */
    function evenCuts(P) {
      var base = [], i = 0;
      for (var k = 0; k < P - 1; k++) { i += Math.round((n - i) / (P - k)); base.push(i); }
      return base;
    }
    function splits(P) {
      var base = evenCuts(P), out = [];
      var span = P === 2 ? 4 : P === 3 ? 2 : 1;
      (function walk(k, prev, cur) {
        if (k === base.length) { out.push(cur.slice()); return; }
        for (var d = -span; d <= span; d++) {
          var b = base[k] + d;
          if (b - prev < 2 || n - b < 2 * (base.length - k)) { continue; }
          cur.push(b); walk(k + 1, b, cur); cur.pop();
        }
      })(0, 0, []);
      return out;
    }
    var top = Math.max(1, Math.ceil(n / 3)), chunks = null;
    for (var P = 1; P <= top && !chunks; P++) {
      var best = null, even = null;
      (P === 1 ? [[]] : splits(P)).forEach(function (cuts, ci) {
        var edges = [0].concat(cuts, [n]), worst = Infinity, sum = 0;
        for (var k = 0; k + 1 < edges.length; k++) {
          var r = slide(edges[k], edges[k + 1]);
          if (!r.ok) { return; }
          worst = Math.min(worst, r.fill); sum += r.fill;
        }
        var c = { worst: worst, sum: sum, edges: edges };
        if (cuts.join() === evenCuts(P).join()) { even = c; }
        /* the most even split wins: its emptiest slide is the fullest */
        if (!best || worst > best.worst + 0.004 || (Math.abs(worst - best.worst) <= 0.004 && sum > best.sum)) {
          best = c;
        }
      });
      /* The even split stays unless another is clearly better: the estimate is
         rough, and the even split is what the board has always done. */
      if (even && best && best.worst < even.worst * 1.12) { best = even; }
      if (best) {
        chunks = [];
        for (var q = 0; q + 1 < best.edges.length; q++) { chunks.push(order(sorted.slice(best.edges[q], best.edges[q + 1]))); }
      }
    }
    if (!chunks) { chunks = bySizeChunks(list, top); }
    var mode = 2;
    while (mode > 0 && !chunks.every(function (c) { return fitScale(c, AW, AH, U, mode) > 0; })) { mode--; }
    return { chunks: chunks, mode: mode, cap: 0, rotate: true };
  }

  /* Everything on one page if it can be done without the smallest bird getting
     too small. As the page fills up, first drop the "heard N times" line, then
     the names (tap a bird to see them); only if even that is too tight does the
     board fall back to several pages. */
  function bestFit(list, AW, AH, U, mode) {
    var asc = list.slice().sort(function (a, b) { return a.cm - b.cm; });
    var desc = list.slice().sort(function (a, b) { return b.cm - a.cm; });
    var byH = list.slice().sort(function (a, b) { return (b.h / b.len) - (a.h / a.len); });
    var best = { s: fitScale(list, AW, AH, U, mode), ord: list }, base = best.s;
    [desc, asc, byH].forEach(function (o) {
      var s = fitScale(o, AW, AH, U, mode);
      /* Rows of mixed sizes are preferred; strict big-to-small order only when it
         is clearly much tighter. */
      if (s > best.s && s > base * 1.14) { best = { s: s, ord: o }; }
    });
    return best;
  }
  function planLayout(list, AW, AH, U) {
    if (wantRotate(list.length)) { return rotatePlan(list, AW, AH, U); }
    var minCm = Math.min.apply(null, list.map(function (b) { return b.cm; }));
    var rel = Math.min(AW, AH) / Math.pow(minCm, 0.8);
    var comfy = 0.105 * rel, floor = 0.075 * rel;
    var ord = order(list), last = null;
    for (var m = 2; m >= 0; m--) {
      last = bestFit(ord, AW, AH, U, m);
      if (last.s >= comfy) { return { chunks: [last.ord], mode: m }; }
    }
    /* The rectangles could not do it comfortably; fitting by outline may. */
    for (var m2 = 2; m2 >= 0; m2--) {
      if (plateScale(ord, AW, AH, U, m2) >= comfy) { return { chunks: [ord], mode: m2 }; }
    }
    if (last.s >= floor) { return { chunks: [last.ord], mode: 0 }; }
    return { chunks: paginate(ord, AW, AH, U), mode: 2 };
  }

  function renderPage(list, AW, AH, U, pi, startIndex, mode, cap, roomy) {
    var s = fitScale(list, AW, AH, U, mode);
    if (cap && cap < s) { s = cap; }
    var pk = pack(list, s, AW, AH, U, mode);
    var el = document.createElement('div');
    el.className = 'page';
    var y = Math.max(0, (AH - pk.H) / 2), idx = startIndex;
    var plate = cap ? null : platePack(list, AW, AH, U, mode, s, roomy);
    var stageTop = stage.getBoundingClientRect().top;
    if (!plate && PLATE_ON) {          /* rows: same limit on crowding */
      var sInk = inkScale(list, AW, AH);
      if (sInk < s) { s = sInk; pk = pack(list, s, AW, AH, U, mode); y = Math.max(0, (AH - pk.H) / 2); }
    }
    if (plate) {
      pk.rows = plate.rows; pk.sky = null;
      /* The packer fills from the top, so a slide of a few big birds (hawks, the
         eagle) can leave an empty band along the bottom. Centre the group in the
         height instead; every bird moves by the same amount, so nothing new can
         touch. */
      var t0 = Infinity, b0 = -Infinity;
      pk.rows.forEach(function (r) { t0 = Math.min(t0, r.at[1]); b0 = Math.max(b0, r.at[1] + r.h); });
      var dy = Math.floor((AH - (b0 - t0)) / 2 - t0);
      if (isFinite(dy) && dy > 2) { pk.rows.forEach(function (r) { r.at[1] += dy; }); }
    }
    else if (pk.sky) {
      /* Spread the plate over the whole area: scale the gaps so the birds use
         the full width and height without changing their size. */
      var sx = pk.sky.W > 0 ? Math.max(1, Math.min(1.6, AW / pk.sky.W)) : 1,
          sy = pk.sky.H > 0 ? Math.max(1, Math.min(1.5, AH / pk.sky.H)) : 1;
      var ox = Math.max(0, (AW - pk.sky.W * sx) / 2), oy = Math.max(0, (AH - pk.sky.H * sy) / 2);
      pk.rows = [];
      var order0 = pk.sky.placed.slice().sort(function (a, b) { return (a.y - b.y) || (a.x - b.x); });
      order0.forEach(function (p) {
        var cx = (p.x + p.it.bw / 2) * sx, cy = (p.y + p.it.bh / 2) * sy;
        var lx = Math.max(0, Math.min(AW - p.it.bw, ox + cx - p.it.bw / 2));
        var ly = Math.max(0, Math.min(AH - p.it.bh, oy + cy - p.it.bh / 2));
        pk.rows.push({ items: [p.it], w: p.it.bw, h: p.it.bh, at: [lx, ly] });
      });
    }
    pk.rows.forEach(function (r, ri) {
      var n = r.items.length, slack = AW - r.w;
      var extra = n > 1 ? Math.min(slack / (n - 1), U * 4) : 0;
      var rowW = r.w + extra * (n - 1);
      var drift = (ri % 2 ? 1 : -1) * U * 1.1 * (0.4 + rnd('r' + ri + ':' + pi));
      var x = r.at ? r.at[0] : Math.max(0, Math.min(AW - rowW, (AW - rowW) / 2 + drift));
      r.items.forEach(function (it) {
        var b = it.b, room = r.h - it.bh;
        var top = r.at ? r.at[1] : y + room * (0.3 + 0.7 * rnd(b.key + ':' + ri));
        var btn = document.createElement('button');
        btn.className = 'bird';
        btn.type = 'button';
        btn.style.left = Math.round(x) + 'px';
        btn.style.top = Math.round(top) + 'px';
        btn.style.width = Math.round(it.bw) + 'px';
        btn.style.setProperty('--i', idx++);
        btn.setAttribute('aria-label', b.name + ', heard ' + timesWord(b.n));
        if (mode < 2) { btn.title = b.name; }
        var img;
        btn.setAttribute('data-name', b.name);
        if (b.ph) {
          img = phArt(Math.round(it.w), Math.round(it.h)); btn.classList.add('ph');
        } else {
          img = new Image();
          img.src = absImg(b.img); img.alt = '';
          img.style.width = Math.round(it.w) + 'px';
          img.style.height = Math.round(it.h) + 'px';   /* known up front, so the page can check itself at once */
          fade(img, b);
        }
        if (arriveSet[b.name]) { btn.classList.add('arrive'); }
        var cap = document.createElement('span');
        cap.className = 'cap';
        var nm = document.createElement('b'); nm.textContent = b.name;
        var ct = document.createElement('span'); ct.textContent = b.ph ? 'no picture yet' : b.count;
        cap.appendChild(nm); cap.appendChild(ct);
        btn.appendChild(img); btn.appendChild(cap);
        btn.appendChild(notesFor(b, it, stageTop + top));
        btn.addEventListener('click', function () { openModal(b.src || b); });
        el.appendChild(btn);
        x += it.bw + pk.gx + extra;
      });
      if (!r.at) { y += r.h + pk.gy; }
    });
    return el;
  }

  /* ---- Music notes: now and then a little puff of two or three notes rises
     from the beak of a bird heard in the last 15 minutes. The beak point comes
     from plates.json ("beak": fractions of the picture plus the way the bird
     faces). ---- */
  function notesFor(b, it, boxTop) {
    var bk = b.beak || (b.ph ? [0.86, 0.33, 'R'] : [0.5, 0.12, 'R']);
    var fs = Math.round(Math.max(22, Math.min(64, Math.sqrt(it.w * it.h) * 0.17)));
    /* Room above the beak (to the top of the window). A bird near the top sends
       its notes out sideways instead of up, so none are cut off. */
    var room = (boxTop || 0) + bk[1] * it.h;
    if (room < fs * 1.5) { fs = Math.max(18, Math.round(room / 1.5)); }
    var n = document.createElement('span');
    n.className = 'notes' + (bk[2] === 'L' ? ' left' : '') + (room < fs * 2.6 ? ' flat' : '');
    n.setAttribute('aria-hidden', 'true');
    n.style.left = Math.round((it.bw - it.w) / 2 + bk[0] * it.w) + 'px';
    n.style.top = Math.round(bk[1] * it.h) + 'px';
    n.style.fontSize = fs + 'px';
    n.innerHTML = '<i>\u266A</i><i>\u266B</i><i>\u266A</i>';
    return n;
  }
  /* Which birds may sing: those heard in the last 15 minutes (minutes ago). */
  var singOn = {};
  function singing() {
    var d = new Date(), now = d.getHours() * 60 + d.getMinutes();
    singOn = {};
    D.birds.forEach(function (b) {
      var last = b.mins && b.mins.length ? b.mins[b.mins.length - 1] : -1;
      if (last >= 0 && now - last >= 0 && now - last < 15) { singOn[b.name] = now - last; }
    });
  }
  setInterval(singing, 15000);
  /* A few at a time, never a chorus: one to three birds show notes at once,
     a new puff starting every 0.5-2 s while fewer than three are going. A bird
     heard again sings next (at most every 6 s); otherwise a bird is picked
     now and then, resting about 5 s between puffs if it was just heard and
     about 25 s if it was heard 15 minutes ago. Only birds heard in
     the last 15 minutes sing. */
  var CHIRP_MS = 3700, chirpAt = {}, chirpJit = {}, chirpQ = [], chirpNext = 0;
  function heardAgain(name) {
    singOn[name] = 0;
    if (chirpQ.every(function (q) { return q.n !== name; })) { chirpQ.push({ n: name, t: Date.now() }); }
  }
  function chirp(el, t) {
    var name = el.getAttribute('data-name'), n = el.querySelector('.notes');
    if (!n) { return; }
    n.classList.toggle('two', Math.random() < 0.3);
    el.classList.remove('chirp'); void el.offsetWidth; el.classList.add('chirp');
    chirpAt[name] = t; chirpJit[name] = 0.75 + Math.random() * 0.5;
    chirpNext = t + 500 + Math.random() * 1200;
    setTimeout(function () { el.classList.remove('chirp'); }, CHIRP_MS);
  }
  function chirpTick() {
    var t = Date.now();
    if (document.hidden || heroOn() || t < chirpNext) { return; }
    var page = stage.querySelector('.page.on') || stage, els = page.querySelectorAll('.bird'), here = {};
    if (page.querySelectorAll('.bird.chirp').length >= 3) { return; }
    for (var i = 0; i < els.length; i++) { here[els[i].getAttribute('data-name')] = els[i]; }
    chirpQ = chirpQ.filter(function (q) { return t - q.t < 30000 && here[q.n] && q.n in singOn; });
    for (var k = 0; k < chirpQ.length; k++) {
      if (t - (chirpAt[chirpQ[k].n] || 0) > 6000 && !here[chirpQ[k].n].classList.contains('chirp')) { chirp(here[chirpQ.splice(k, 1)[0].n], t); return; }
    }
    var cands = [], total = 0;
    for (var name in here) {
      if (!(name in singOn)) { continue; }
      var ago = singOn[name];
      if (here[name].classList.contains('chirp') || t - (chirpAt[name] || 0) < (5 + ago * 1.3) * 1000 * (chirpJit[name] || 1)) { continue; }
      var w = 1 / (1 + ago / 3);
      cands.push([name, w]); total += w;
    }
    if (!cands.length) { return; }
    var r = Math.random() * total;
    for (var c = 0; c < cands.length; c++) { r -= cands[c][1]; if (r <= 0 || c === cands.length - 1) { chirp(here[cands[c][0]], t); return; } }
  }
  setInterval(chirpTick, 500);

  /* The blank card for a bird with no picture yet: a dashed pencil outline. */
  var PH_SVG = '<svg viewBox="0 0 560 440" aria-hidden="true"><g fill="rgba(255,252,242,.55)" ' +
    'stroke="#a89f88" stroke-width="3" stroke-dasharray="11 9" stroke-linecap="round" ' +
    'stroke-linejoin="round"><path d="M40 372Q290 330 520 292" fill="none"/>' +
    '<path d="M170 238L40 312L62 332L196 272Z"/>' +
    '<ellipse cx="285" cy="215" rx="140" ry="92" transform="rotate(-14 285 215)"/>' +
    '<circle cx="400" cy="140" r="60"/><path d="M452 128L508 148L452 166Z"/>' +
    '<path d="M262 300L252 346M312 296L318 342" fill="none"/></g>' +
    '<text x="272" y="258" text-anchor="middle" font-size="132" fill="#a89f88" ' +
    'font-family="Georgia,serif">?</text></svg>';
  function phArt(w, h) {
    var d = document.createElement('div');
    d.className = 'phart';
    if (w) { d.style.width = w + 'px'; d.style.height = h + 'px'; }
    d.innerHTML = PH_SVG;
    return d;
  }

  function show(i) {
    current = (i + pages.length) % pages.length;
    pages.forEach(function (p, k) { p.classList.toggle('on', k === current); });
    var ds = dotsEl.children;
    for (var k = 0; k < ds.length; k++) { ds[k].classList.toggle('on', k === current); }
  }
  function restartAuto() {
    clearInterval(autoTimer);
    if (pages.length > 1) {
      autoTimer = setInterval(function () {
        if (!modal.classList.contains('open')) { show(current + 1); }
      }, 22000);
    }
  }

  var FIT = 1, lastW = 0, lastH = 0;
  /* How far any bird (name included) sticks out past the picture area or the
     visible screen, in pixels. Measured on the real page, so it catches any
     difference between what was planned and what the phone or TV really shows. */
  function overflowPx() {
    var sr = stage.getBoundingClientRect(), foot = document.querySelector('.foot');
    var floor = Math.min(sr.bottom, window.innerHeight - (foot ? foot.offsetHeight : 0));
    var on = stage.querySelector('.page.on') || stage, els = on.querySelectorAll('.bird'), w = 0;
    for (var i = 0; i < els.length; i++) {
      var r = els[i].getBoundingClientRect();
      w = Math.max(w, r.bottom - floor, sr.top - r.top, r.right - sr.right, sr.left - r.left);
    }
    return w;
  }
  function build(again, tries) {
    var t0 = window.performance ? performance.now() : 0;
    root.style.setProperty('--appH', window.innerHeight + 'px');
    var U = unit();
    root.style.setProperty('--u', U + 'px');
    stage.innerHTML = ''; dotsEl.innerHTML = ''; pages = [];
    var AW = stage.clientWidth, AH = stage.clientHeight;
    lastW = AW; lastH = AH;
    var PH = Math.max(40, Math.floor(AH * FIT));
    var list = shown();
    HOUR_SHOWN = {};
    list.forEach(function (b) { HOUR_SHOWN[b.name] = 1; });
    if (!list.length) {
      var e = document.createElement('div'), off = LISTEN && LISTEN.state === 'off';
      e.className = 'empty';
      e.innerHTML = '<svg viewBox="0 0 120 30" fill="none" stroke="#3d6a8a" stroke-width="1.4" ' +
        'stroke-linecap="round"><path d="M2 15h14l4-9 5 18 5-14 4 8 4-4h8l4-10 5 20 5-16 4 6 4-2h22"/></svg>' +
        '<p class="big"></p><p class="small"></p>';
      e.querySelector('.big').textContent = off ? 'The mic is off' : (VIEW === 'hour' ? 'A fresh hour' : 'Listening');
      e.querySelector('.small').textContent = VIEW === 'hour'
        ? (off ? 'No birds this hour.' : 'Waiting for the first bird of ' + hourSpan() + '.')
        : 'No birds heard yet today.';
      stage.appendChild(e);
    } else {
      var plan = planLayout(list, AW, PH, U), seen = 0;
      stage.className = 'stage caps' + plan.mode;
      plan.chunks.forEach(function (c, pi) {
        var el = renderPage(c, AW, PH, U, pi, seen, plan.mode, plan.cap, plan.rotate); seen += c.length;
        stage.appendChild(el); pages.push(el);
      });
      if (pages.length === 1 && plan.mode < 2) {
        var hint = document.createElement('span');
        hint.className = 'hint'; hint.textContent = 'Tap a bird for its name';
        dotsEl.appendChild(hint);
      }
      if (pages.length > 1) {
        pages.forEach(function (p, k) {
          var d = document.createElement('button');
          d.className = 'dot'; d.type = 'button';
          d.setAttribute('aria-label', 'Page ' + (k + 1) + ' of ' + pages.length);
          d.addEventListener('click', function () { show(k); restartAuto(); });
          dotsEl.appendChild(d);
        });
      }
      show(0); restartAuto(); singing();
    }
    var over = list.length ? overflowPx() : 0;
    if (over > 1.5 && (tries || 0) < 6) {
      FIT = Math.max(0.45, FIT * Math.max(0.5, (PH - over - 2) / PH));
      build(again, (tries || 0) + 1); return;
    }
    if (!again && Math.abs(stage.clientHeight - AH) > 1) { build(true); }
    if (window.performance) { window.__bbBuildMs = Math.round(performance.now() - t0); }
  }

  /* Tap a bird: its plate, name, count and when it was heard. */
  var FADE = 'linear-gradient(to bottom, transparent 0, #000 11%, #000 89%, transparent 100%)';
  function fade(img, b) {
    if (b.trunk) { img.style.webkitMaskImage = FADE; img.style.maskImage = FADE; }
  }
  function once(el, cls) { el.classList.remove(cls); void el.offsetWidth; el.classList.add(cls); }
  function layerImg(src, g, cls) {
    var el = document.createElement('img');
    el.src = src; el.alt = ''; el.className = 'layer ' + cls;
    el.style.left = g.left; el.style.top = g.top; el.style.width = g.width;
    el.style.transformOrigin = g.ox + ' ' + g.oy;
    return el;
  }
  function stopAnim() { clearInterval(tailTimer); clearInterval(headTimer); }
  function hourLabel(h) { return (h % 12 || 12) + (h < 12 ? 'a' : 'p'); }
  function openModal(b) {
    stopAnim(); mstage.innerHTML = '';
    $('card').style.background = b.anim ? b.anim.bg : '';
    mstage.classList.toggle('plate', !!b.anim);
    mstage.style.setProperty('--plate', b.anim ? b.anim.bg : 'transparent');
    var main = new Image(); main.className = 'main'; main.alt = b.name;
    if (b.anim) {
      main.src = b.anim.base; mstage.appendChild(main);
      var t = layerImg(b.anim.tail, b.anim.tailGeom, 'tail');
      var h = layerImg(b.anim.head, b.anim.headGeom, 'head');
      mstage.appendChild(t); mstage.appendChild(h);
      if (!reduce) {
        once(t, 'flick-now');
        setTimeout(function () { once(h, 'twitch-now'); }, 900);
        tailTimer = setInterval(function () { once(t, 'flick-now'); }, 3500);
        headTimer = setInterval(function () { once(h, 'twitch-now'); }, 4500);
      }
    } else if (b.ph) {
      mstage.appendChild(phArt());
    } else { main.src = absImg(b.img); fade(main, b); mstage.appendChild(main); }
    $('m-note').textContent = b.ph ? 'There is no picture for this bird yet.' : '';
    $('m-name').textContent = b.name;
    $('m-sci').textContent = b.sci;
    $('m-n').textContent = 'Heard ' + timesWord(b.n) + ' today';
    $('m-rng').textContent = b.n === 1 ? 'At ' + b.first
      : 'First at ' + b.first + ', last at ' + b.last;
    stopModalCall(); modalBird = b; fixReset(b);
    $('m-call').hidden = !b.snd;
    $('m-by').textContent = b.sndby ? 'Recorded by ' + b.sndby : '';
    var strip = $('m-strip'), lab = $('m-lab');
    strip.innerHTML = ''; lab.innerHTML = '';
    var A = 300, B = 1260, span = B - A;   /* 5 am to 9 pm */
    b.mins.forEach(function (m) {
      var i = document.createElement('i');
      i.style.left = Math.max(0, Math.min(100, (m - A) / span * 100)) + '%';
      strip.appendChild(i);
    });
    [6, 9, 12, 15, 18, 21].forEach(function (hr) {
      var s = document.createElement('span');
      s.style.left = ((hr * 60 - A) / span * 100) + '%';
      s.textContent = hourLabel(hr);
      lab.appendChild(s);
    });
    modal.classList.add('open');
    $('close').focus();
  }
  /* The play button on a bird's card: its call from xeno-canto, start to end. */
  var modalAudio = null, modalBird = null;
  function stopModalCall() {
    if (modalAudio) { try { modalAudio.pause(); } catch (e) {} modalAudio = null; }
    $('m-play').classList.remove('on'); $('m-play-t').textContent = 'Play its call';
  }
  $('m-play').addEventListener('click', function (e) {
    e.stopPropagation();
    if (modalAudio) { stopModalCall(); return; }
    if (!modalBird || !modalBird.snd) { return; }
    hush();
    var a = new Audio(absImg(modalBird.snd));
    modalAudio = a;
    $('m-play').classList.add('on'); $('m-play-t').textContent = 'Stop';
    a.addEventListener('ended', function () { if (modalAudio === a) { stopModalCall(); } });
    a.addEventListener('error', function () { if (modalAudio === a) { stopModalCall(); } });
    var pr = a.play();
    if (pr && pr.catch) { pr.catch(function () { if (modalAudio === a) { stopModalCall(); } }); }
  });
  function closeModal() { stopModalCall(); stopFixClip(); modal.classList.remove('open'); stopAnim(); mstage.innerHTML = ''; $('card').style.background = ''; }
  /* ---- Wrong bird? (screens at home only) ----
     Lists today's recordings of the bird on its card, each with the clip
     BirdNET-Go saved. "Not this bird" marks that recording as a false positive
     in BirdNET-Go (the board leaves it out from then on); Undo puts it back.
     "Never show" adds the bird to ignore-species.txt. */
  var fixBird = null, fixItems = [], fixAudio = null, fixBtn = null, neverArmed = 0;
  function stopFixClip() {
    if (fixAudio) { try { fixAudio.pause(); } catch (e) {} fixAudio = null; }
    if (fixBtn) { fixBtn.classList.remove('on'); fixBtn = null; }
  }
  function fixReset(b) {
    fixBird = b; fixItems = []; neverArmed = 0; stopFixClip();
    $('m-fix').hidden = !CAN_SWITCH;
    $('m-fix-box').hidden = true; $('m-fix-open').setAttribute('aria-expanded', 'false');
    $('m-fix-list').innerHTML = ''; $('m-fix-msg').textContent = '';
    $('m-fix-never').textContent = 'Never show ' + b.name; $('m-fix-never').classList.remove('armed');
    $('m-fix-never').hidden = false;
  }
  function fixPost(url, body) {
    return fetch(API + url, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Bird-Station': '1' },
      body: JSON.stringify(body) }).then(function (r) { if (!r.ok) { throw new Error('HTTP ' + r.status); } return r.json(); });
  }
  function fixDraw() {
    var list = $('m-fix-list'); list.innerHTML = '';
    var left = 0;
    fixItems.forEach(function (it) {
      if (!it.wrong) { left++; }
      var li = document.createElement('li'); li.className = it.wrong ? 'off' : '';
      var pb = document.createElement('button'); pb.type = 'button'; pb.className = 'fx-play';
      pb.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path class="p-go" fill="currentColor" d="M8 5v14l11-7z"/><path class="p-stop" fill="currentColor" d="M7 7h10v10H7z"/></svg>';
      pb.setAttribute('aria-label', 'Play the recording from ' + it.at);
      if (!it.clip) { pb.disabled = true; pb.title = 'No recording was saved for this one'; }
      pb.addEventListener('click', function () {
        if (fixBtn === pb) { stopFixClip(); return; }
        stopFixClip(); stopModalCall(); hush();
        var a = new Audio(API + it.clip); fixAudio = a; fixBtn = pb; pb.classList.add('on');
        a.addEventListener('ended', function () { if (fixAudio === a) { stopFixClip(); } });
        var p = a.play(); if (p && p.catch) { p.catch(function () { if (fixAudio === a) { stopFixClip(); } }); }
      });
      var t = document.createElement('span'); t.className = 'fx-t';
      var tb = document.createElement('b'); tb.textContent = it.at;
      var ts = document.createElement('span'); ts.textContent = it.conf + '% sure';
      t.appendChild(tb); t.appendChild(ts);
      var mb = document.createElement('button'); mb.type = 'button'; mb.className = 'fx-mark';
      mb.textContent = it.wrong ? 'Undo' : 'Not this bird';
      mb.addEventListener('click', function () { fixMark([it], !it.wrong); });
      li.appendChild(pb); li.appendChild(t); li.appendChild(mb);
      list.appendChild(li);
    });
    var all = $('m-fix-all');
    all.hidden = left < 2;
    all.textContent = 'None of these were a ' + fixBird.name;
  }
  function fixMark(items, wrong) {
    var ids = items.map(function (it) { return it.id; });
    $('m-fix-msg').textContent = 'Saving\u2026';
    fixPost('/api/review', { ids: ids, wrong: wrong }).then(function () {
      items.forEach(function (it) { it.wrong = wrong; });
      var gone = fixItems.filter(function (it) { return it.wrong; }).length, left = fixItems.length - gone;
      $('m-fix-msg').textContent = left === 0
        ? 'All marked. ' + fixBird.name + ' comes off the board when you close this.'
        : (gone ? gone + ' marked as not this bird. The board updates when you close this.' : 'Put back.');
      $('m-n').textContent = left ? 'Heard ' + timesWord(left) + ' today' : 'Every recording marked as not this bird';
      fixDraw();
    }).catch(function () { $('m-fix-msg').textContent = 'Could not save that. Is the PC on? Try again in a moment.'; });
  }
  $('m-fix-open').addEventListener('click', function () {
    var box = $('m-fix-box'), open = box.hidden;
    box.hidden = !open; this.setAttribute('aria-expanded', open ? 'true' : 'false');
    if (!open || !fixBird) { stopFixClip(); return; }
    var b = fixBird;
    $('m-fix-msg').textContent = 'Loading today\u2019s recordings\u2026';
    fetch(API + '/api/heard?sci=' + encodeURIComponent(b.sci || b.name), { cache: 'no-store' })
      .then(function (r) { if (!r.ok) { throw new Error('HTTP ' + r.status); } return r.json(); })
      .then(function (d) {
        if (fixBird !== b) { return; }
        fixItems = d.items || [];
        $('m-fix-msg').textContent = fixItems.length ? '' : 'No recordings of it today.';
        fixDraw();
      })
      .catch(function () { if (fixBird === b) { $('m-fix-msg').textContent = 'Could not load the recordings. Is the PC on?'; } });
  });
  $('m-fix-all').addEventListener('click', function () {
    fixMark(fixItems.filter(function (it) { return !it.wrong; }), true);
  });
  $('m-fix-never').addEventListener('click', function () {
    var btn = this, b = fixBird;
    if (!b) { return; }
    if (Date.now() - neverArmed > 6000) {      /* two taps, so it is never done by accident */
      neverArmed = Date.now(); btn.classList.add('armed');
      btn.textContent = 'Tap again to hide ' + b.name + ' for good';
      setTimeout(function () { if (Date.now() - neverArmed >= 6000 && fixBird === b) { btn.classList.remove('armed'); btn.textContent = 'Never show ' + b.name; } }, 6100);
      return;
    }
    neverArmed = 0; btn.classList.remove('armed');
    $('m-fix-msg').textContent = 'Saving\u2026';
    fixPost('/api/hide', { name: b.name }).then(function () {
      $('m-fix-msg').textContent = b.name + ' is hidden from now on (it is listed in ignore-species.txt on the PC).';
      btn.hidden = true;
    }).catch(function () { $('m-fix-msg').textContent = 'Could not save that. Is the PC on?'; });
  });
  $('close').addEventListener('click', closeModal);
  modal.addEventListener('click', function (e) { if (e.target === modal) { closeModal(); } });
  document.addEventListener('keydown', function (e) {
    if (e.target && e.target.tagName === 'INPUT') { if (e.key === 'Escape') { closeMusic(); } return; }
    if (e.key === 'Escape') {
      if (heroOn()) { closeHero(true); }
      else if (modal.classList.contains('open')) { closeModal(); }
      else if (musicOpen()) { closeMusic(); }
      else if (listenOpen()) { closeListen(); }
    }
    else if (e.key === 'ArrowRight' && pages.length > 1) { show(current + 1); restartAuto(); }
    else if (e.key === 'ArrowLeft' && pages.length > 1) { show(current - 1); restartAuto(); }
  });

  /* Swipe to turn the page. */
  var sx = null;
  stage.addEventListener('pointerdown', function (e) { sx = e.clientX; lastTouch = Date.now(); });
  stage.addEventListener('pointerup', function (e) {
    if (sx !== null && pages.length > 1) {
      var dx = e.clientX - sx;
      if (Math.abs(dx) > 60) { show(current + (dx < 0 ? 1 : -1)); restartAuto(); }
    }
    sx = null;
  });
  ['pointerdown', 'keydown'].forEach(function (ev) {
    document.addEventListener(ev, function () { lastTouch = Date.now(); });
  });

  /* ---- Today / This hour ----
     "This hour" starts from a clean slate on the hour: only birds heard since
     then are on the board, each landing as it is heard, with its count for the
     hour. "Today" is everything heard today. Each screen remembers its choice
     (?view=hour or ?view=today sets it from the address). */
  var VIEW = 'today', HOUR_SHOWN = {}, viewHour = new Date().getHours();
  try {
    var vq = /[?&]view=(today|hour)/.exec(location.search);
    if (vq) { localStorage.setItem('bb-view', vq[1]); }
    if (localStorage.getItem('bb-view') === 'hour') { VIEW = 'hour'; }
  } catch (e) { if (/[?&]view=hour/.test(location.search)) { VIEW = 'hour'; } }
  function hourLabelLong(h) { h = ((h % 24) + 24) % 24; return (h % 12 || 12) + (h < 12 ? ' AM' : ' PM'); }
  function hourSpan() { var h = new Date().getHours(); return hourLabelLong(h) + ' – ' + hourLabelLong(h + 1); }
  function hourCount(b) {
    var a = new Date().getHours() * 60, k = 0;
    (b.mins || []).forEach(function (m) { if (m >= a && m < a + 60) { k++; } });
    return k;
  }
  function hourBirds() {
    var out = [];
    D.birds.forEach(function (b) {
      var k = hourCount(b);
      if (!k) { return; }
      var c = Object.create(b);
      c.n = k; c.count = 'heard ' + timesWord(k); c.src = b;
      out.push(c);
    });
    return out;
  }
  function shown() { return VIEW === 'hour' ? hourBirds() : D.birds; }
  /* Header, footer, night. */
  $('date').textContent = D.date;
  function weather(W) {
    var box = $('wx');
    if (!W || !W.kind) { box.hidden = true; return; }
    $('wxuse').setAttribute('href', '#wx-' + W.kind);
    $('wxt').innerHTML = W.t + '<sup>\u00b0</sup>';
    box.setAttribute('aria-label', W.t + ' degrees, ' + W.word + ', high ' + W.hi + ', low ' + W.lo);
    box.title = W.word + ' \u00b7 high ' + W.hi + '\u00b0, low ' + W.lo + '\u00b0';
    box.hidden = false;
  }
  weather(D.wx);
  $('where').textContent = D.where;
  if (!D.where) { $('where').style.display = 'none'; }
  function header() {
    var n = shown().length;
    $('h1t').textContent = VIEW === 'hour' ? 'Heard this hour' : 'Heard today';
    $('count').textContent = VIEW === 'hour' ? (n ? n + ' species \u00b7 ' : '') + hourSpan() :
      (n === 0 ? '' : n + (n === 1 ? ' species' : ' species heard'));
    $('upd').textContent = (liveOK ? 'Live \u00b7 ' : 'Updated ') + D.updated;
  }
  header();
  /* Night dimming is off. Put ?night on the address to turn it on for one screen. */
  var NIGHT = /[?&]night(?:&|#|$)/.test(location.search);
  function night() {
    var now = Date.now() / 1000, isNight;
    if (!NIGHT) { document.body.classList.remove('night'); return; }
    if (D.sun) { isNight = now < D.sun[0] - 1800 || now > D.sun[1] + 1800; }
    else { var h = new Date().getHours(); isNight = h >= 20 || h < 6; }
    document.body.classList.toggle('night', isNight);
  }
  night(); setInterval(night, 60000);

  build();
  document.body.classList.add('intro');
  setTimeout(function () { document.body.classList.remove('intro'); }, 3500);
  var rt = null;
  function rebuildSoon() { clearTimeout(rt); rt = setTimeout(function () { FIT = 1; build(); }, 180); }
  window.addEventListener('resize', rebuildSoon);
  window.addEventListener('orientationchange', rebuildSoon);
  if (window.visualViewport) { window.visualViewport.addEventListener('resize', rebuildSoon); }
  if (window.ResizeObserver) {
    new ResizeObserver(function () {
      if (Math.abs(stage.clientWidth - lastW) >= 2 || Math.abs(stage.clientHeight - lastH) >= 2) { rebuildSoon(); }
    }).observe(stage);
  }
  /* ---- Music: Spotify's own player, in a small panel ----
     The note button at the bottom right opens it. It starts on the Peaceful Piano
     playlist; the chips switch to another one, and pasting any Spotify link (a
     playlist, album, song or artist) plays that instead. The choice is remembered
     on that screen. Spotify's player decides what you hear: sign in to Spotify
     inside it for full songs. While the player is loaded the board does not reload
     itself (a reload would cut the music off), for up to 12 hours.
     ?music=off hides the button on one screen; ?music=on brings it back. */
  var MUSIC_PRESETS = [
    { u: 'playlist:37i9dQZF1DX4sWSpwq3LiO', t: 'Peaceful Piano' },
    { u: 'playlist:37i9dQZF1DX7K31D69s4M1', t: 'Piano in the Background' },
    { u: 'playlist:37i9dQZF1DX4PP3DA4J0N8', t: 'Nature Sounds' },
    { u: 'playlist:37i9dQZF1DX3Ogo9pFvBkY', t: 'Ambient Relaxation' }
  ];
  var music = $('music'), mbtn = $('mbtn'), mframe = $('m-frame'), musicCur = MUSIC_PRESETS[0].u,
      musicSaved = [], musicLoaded = false, musicSince = 0;
  try {
    var mq = /[?&]music=(on|off)/.exec(location.search);
    if (mq) { if (mq[1] === 'off') { localStorage.setItem('bb-music-off', '1'); } else { localStorage.removeItem('bb-music-off'); } }
    if (localStorage.getItem('bb-music-off') === '1') { document.documentElement.classList.add('nomusic'); }
    var ms = JSON.parse(localStorage.getItem('bb-music') || 'null');
    if (ms && /^[a-z]+:[A-Za-z0-9]+$/.test(ms.cur || '')) { musicCur = ms.cur; }
    if (ms && ms.saved && ms.saved.length) {
      musicSaved = ms.saved.filter(function (x) { return x && /^[a-z]+:[A-Za-z0-9]+$/.test(x.u || ''); }).slice(0, 6);
    }
  } catch (e) { /* storage blocked: the first playlist is used each time */ }
  function musicHold() { return (musicLoaded && Date.now() - musicSince < 43200000) || voiceHold(); }
  function musicOpen() { return music.classList.contains('open'); }
  function saveMusic() { try { localStorage.setItem('bb-music', JSON.stringify({ cur: musicCur, saved: musicSaved })); } catch (e) {} }
  /* A Spotify link, an app address (spotify:playlist:...) or even pasted embed code. */
  function parseSpotify(text) {
    text = String(text || '');
    var m = /spotify:(playlist|album|track|artist|episode|show):([A-Za-z0-9]{10,30})/.exec(text) ||
      /open\.spotify\.com\/(?:intl-[a-z-]+\/)?(?:embed\/)?(?:user\/[^\/?#\s"]+\/)?(playlist|album|track|artist|episode|show)\/([A-Za-z0-9]{10,30})/i.exec(text);
    return m ? m[1].toLowerCase() + ':' + m[2] : '';
  }
  function sizeMusic() {
    var f = mframe.querySelector('iframe');
    if (!f) { return; }
    var kind = mframe.getAttribute('data-kind'), small = kind === 'track' || kind === 'episode';
    f.height = small ? 152 : Math.max(232, Math.min(352, (window.innerHeight || 700) - 290));
  }
  function drawChips() {
    var box = $('m-chips');
    box.innerHTML = '';
    function add(item, removable) {
      var wrap = document.createElement('span'), b = document.createElement('button');
      wrap.className = 'chip' + (item.u === musicCur ? ' on' : '');
      b.type = 'button'; b.textContent = item.t;
      b.addEventListener('click', function () { loadMusic(item.u); });
      wrap.appendChild(b);
      if (removable) {
        var x = document.createElement('button');
        x.type = 'button'; x.className = 'c-x'; x.textContent = '×'; x.setAttribute('aria-label', 'Remove ' + item.t);
        x.addEventListener('click', function () {
          musicSaved = musicSaved.filter(function (s) { return s.u !== item.u; });
          saveMusic(); drawChips();
        });
        wrap.appendChild(x);
      }
      box.appendChild(wrap);
    }
    MUSIC_PRESETS.forEach(function (p) { add(p, false); });
    musicSaved.forEach(function (p) { add(p, true); });
  }
  function loadMusic(u) {
    var p = u.split(':'), f = mframe.querySelector('iframe');
    if (!f) {
      f = document.createElement('iframe');
      f.title = 'Spotify player';
      f.setAttribute('allow', 'autoplay; clipboard-write; encrypted-media; fullscreen; picture-in-picture');
      f.setAttribute('allowfullscreen', '');
      f.setAttribute('frameborder', '0');
      mframe.appendChild(f);
    }
    f.src = 'https://open.spotify.com/embed/' + p[0] + '/' + p[1] + '?utm_source=generator';
    mframe.setAttribute('data-kind', p[0]);
    musicCur = u; musicLoaded = true; musicSince = Date.now();
    document.body.classList.add('music-on');
    sizeMusic(); drawChips(); saveMusic();
  }
  function openMusic() {
    if (!musicLoaded) { loadMusic(musicCur); }
    music.classList.add('open'); music.setAttribute('aria-hidden', 'false');
    mbtn.setAttribute('aria-expanded', 'true');
  }
  function closeMusic() {
    music.classList.remove('open'); music.setAttribute('aria-hidden', 'true');
    mbtn.setAttribute('aria-expanded', 'false');
  }
  function stopMusic() {
    mframe.innerHTML = ''; musicLoaded = false;
    document.body.classList.remove('music-on');
    closeMusic();
  }
  /* A pasted link gets a chip of its own, named by Spotify when it answers. */
  function nameMusic(item) {
    if (!window.fetch) { return; }
    var p = item.u.split(':');
    fetch('https://open.spotify.com/oembed?url=' + encodeURIComponent('https://open.spotify.com/' + p[0] + '/' + p[1]))
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (j) { if (j && j.title) { item.t = String(j.title).slice(0, 40); saveMusic(); drawChips(); } })
      .catch(function () { /* keeps the plain label */ });
  }
  mbtn.addEventListener('click', function () { if (musicOpen()) { closeMusic(); } else { openMusic(); } });
  $('m-x').addEventListener('click', closeMusic);
  $('m-stop').addEventListener('click', stopMusic);
  $('m-form').addEventListener('submit', function (e) {
    e.preventDefault();
    var inp = $('m-in'), err = $('m-err'), u = parseSpotify(inp.value);
    if (!u) { err.textContent = 'That is not a Spotify link. In Spotify, choose Share, then Copy link.'; return; }
    err.textContent = ''; inp.value = '';
    var known = MUSIC_PRESETS.concat(musicSaved).some(function (q) { return q.u === u; });
    if (!known) {
      var kind = u.split(':')[0], item = { u: u, t: kind.charAt(0).toUpperCase() + kind.slice(1) };
      musicSaved.unshift(item); musicSaved = musicSaved.slice(0, 6);
      nameMusic(item);
    }
    loadMusic(u);
  });
  $('m-in').addEventListener('input', function () { $('m-err').textContent = ''; });
  window.addEventListener('resize', sizeMusic);
  drawChips();
  /* ---- Voice: a calm voice reads each new-bird card, then the bird calls ----
     The speaker button next to the note turns it on or off (on by default; each
     screen remembers). Browsers only allow sound after someone has touched the
     page, so after the page loads, one tap anywhere is needed; until then the
     speaker button shows a dot. Quiet before 7 AM and from 9 PM
     (?voicehours=6-22 changes that on one screen). ?voice=Aria picks a voice by
     name; ?voice= alone goes back to choosing automatically. The call is
     sounds/<genus-species>.mp3 (from xeno-canto), played for up to 12 seconds. */
  var VOICE_RATE = 0.84, VOICE_PITCH = 0.92, CALL_MAX_MS = 12000, VOICE_DELAY_MS = 1200;
  var vbtn = $('vbtn'), voiceOn = true, voiceFrom = 7, voiceTo = 21, voiceWant = '',
      voiceReady = false, voiceSince = 0, voiceGreeted = false, voiceToken = 0,
      voiceKeep = [], callAudio = null, callTimers = [];
  var canSpeak = 'speechSynthesis' in window && 'SpeechSynthesisUtterance' in window;
  try {
    if (localStorage.getItem('bb-voice') === 'off') { voiceOn = false; }
    var vh = /[?&]voicehours=(\d{1,2})-(\d{1,2})/.exec(location.search);
    if (vh) { localStorage.setItem('bb-vhours', vh[1] + '-' + vh[2]); }
    var vs = /^(\d{1,2})-(\d{1,2})$/.exec(localStorage.getItem('bb-vhours') || '');
    if (vs) { voiceFrom = +vs[1]; voiceTo = +vs[2]; }
    var vn = /[?&]voice=([^&#]*)/.exec(location.search);
    if (vn) { localStorage.setItem('bb-voice-name', decodeURIComponent(vn[1].replace(/\+/g, ' '))); }
    voiceWant = localStorage.getItem('bb-voice-name') || '';
  } catch (e) { /* storage blocked: defaults */ }
  if (navigator.userActivation && navigator.userActivation.hasBeenActive) { voiceReady = true; voiceSince = Date.now(); }
  function voiceHold() { return voiceOn && voiceReady && Date.now() - voiceSince < 43200000; }
  try {        /* the page reloaded itself for an update: is sound still allowed? */
    if (sessionStorage.getItem('bb-voice-was') === '1') {
      sessionStorage.removeItem('bb-voice-was');
      if (voiceOn && !voiceReady) {
        var probe = new Audio('data:audio/wav;base64,UklGRrQBAABXQVZFZm10IBAAAAABAAEAQB8AAEAfAAABAAgAZGF0YZABAACAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICAgICA'), pr = probe.play();
        if (pr && pr.then) { pr.then(function () { voiceReady = true; voiceGreeted = true; voiceSince = Date.now(); drawVoice(); }, function () {}); }
      }
    }
  } catch (e) { /* no storage: one tap turns the voice back on */ }
  function voiceQuiet() { var h = new Date().getHours(); return h < voiceFrom || h >= voiceTo; }
  function drawVoice() {
    vbtn.setAttribute('aria-pressed', voiceOn ? 'true' : 'false');
    vbtn.classList.toggle('off', !voiceOn);
    vbtn.classList.toggle('wait', voiceOn && !voiceReady);
    vbtn.title = !voiceOn ? 'Voice is off. Tap to turn it on.' :
      (voiceReady ? 'Voice is on. Tap to turn it off.' : 'Tap anywhere to let the board speak.');
  }
  /* A calm, natural voice if this device has one: Edge's "Natural" voices, the
     Mac's Premium/Enhanced ones, then Google's, then any English voice. */
  var CALM = /aria|jenny|michelle|ava|emma|libby|sonia|natasha|clara|samantha|allison|serena|karen|moira|tessa|zoe|susan|female/i;
  function pickVoice() {
    if (!canSpeak) { return null; }
    var all = speechSynthesis.getVoices(), en = all.filter(function (v) { return /^en(-|_|$)/i.test(v.lang); });
    if (voiceWant) {
      var w = voiceWant.toLowerCase();
      for (var i = 0; i < all.length; i++) { if (all[i].name.toLowerCase().indexOf(w) >= 0) { return all[i]; } }
    }
    var best = null, bestScore = -1;
    en.forEach(function (v) {
      var n = v.name, sc = 0;
      if (/natural/i.test(n)) { sc += 60; }
      if (/premium/i.test(n)) { sc += 55; } else if (/enhanced/i.test(n)) { sc += 45; }
      if (/^google/i.test(n)) { sc += 30; }
      if (CALM.test(n)) { sc += 15; }
      if (/en[-_]us/i.test(v.lang)) { sc += 4; } else if (/en[-_]gb/i.test(v.lang)) { sc += 3; }
      if (/zarvox|whisper|bad news|bells|boing|bubbles|cellos|good news|jester|organ|superstar|trinoids|wobble|albert|fred|junior|ralph|grandpa|grandma|eddy|flo|reed|rocko|sandy|shelley/i.test(n)) { sc -= 100; }
      if (sc > bestScore) { bestScore = sc; best = v; }
    });
    return best;
  }
  if (canSpeak && speechSynthesis.addEventListener) { speechSynthesis.addEventListener('voiceschanged', function () {}); }
  function stopCall(fast) {
    callTimers.forEach(clearTimeout); callTimers = [];
    var a = callAudio; callAudio = null;
    if (!a) { return; }
    if (fast) { try { a.pause(); } catch (e) {} return; }
    var v = a.volume, step = function () {
      v -= 0.08;
      if (v <= 0) { try { a.pause(); } catch (e) {} return; }
      a.volume = v; setTimeout(step, 120);
    };
    step();
  }
  function hush() {
    voiceToken++;
    voiceKeep = [];
    if (canSpeak) { try { speechSynthesis.cancel(); } catch (e) {} }
    if (voxAudio) { try { voxAudio.pause(); } catch (e) {} voxAudio = null; }
    stopCall(true);
  }
  /* Recorded announcements (make_voices.py): the same soft voice on every screen. */
  var voxAudio = null;
  function playClip(url, token, done) {
    if (token !== voiceToken) { return; }
    var a = new Audio(absImg(url)), moved = false;
    function go() { if (moved) { return; } moved = true; clearTimeout(safety); if (voxAudio === a) { voxAudio = null; } if (token === voiceToken && done) { done(); } }
    voxAudio = a; a.volume = 1;
    a.addEventListener('ended', go);
    a.addEventListener('error', go);
    var safety = setTimeout(go, 60000);
    var p = a.play();
    if (p && p.catch) { p.catch(go); }
  }
  function playCall(b, token, done) {
    var fin = false;
    function end() { if (fin) { return; } fin = true; if (done && token === voiceToken) { done(); } }
    if (!b.snd || token !== voiceToken) { end(); return; }
    var a = new Audio(absImg(b.snd));
    a.volume = 0; callAudio = a;
    var p = a.play();
    if (p && p.catch) { p.catch(end); }
    a.addEventListener('error', end);
    var v = 0, up = function () {
      if (callAudio !== a) { return; }
      v = Math.min(0.85, v + 0.1); a.volume = v;
      if (v < 0.85) { callTimers.push(setTimeout(up, 100)); }
    };
    up();
    a.addEventListener('ended', function () { if (callAudio === a) { callAudio = null; } end(); });
    callTimers.push(setTimeout(function () { if (callAudio === a) { stopCall(false); } setTimeout(end, 1400); }, CALL_MAX_MS));
  }
  function sayLines(lines, token, done) {
    var voice = pickVoice(), i = 0;
    function next() {
      if (token !== voiceToken) { return; }
      if (i >= lines.length) { if (done) { done(); } return; }
      var text = lines[i++], u = new SpeechSynthesisUtterance(text), moved = false;
      function go(pause) { if (moved) { return; } moved = true; clearTimeout(safety); setTimeout(next, pause); }
      if (voice) { u.voice = voice; u.lang = voice.lang; } else { u.lang = 'en-US'; }
      u.rate = VOICE_RATE; u.pitch = VOICE_PITCH; u.volume = 1;
      u.onend = function () { go(700); };
      u.onerror = function () { go(300); };
      var safety = setTimeout(function () { go(300); }, 4000 + text.length * 110);
      voiceKeep.push(u);          /* some browsers drop the end event of a forgotten utterance */
      speechSynthesis.speak(u);
    }
    next();
  }
  function factLines(fact) {
    return (fact || '').match(/[^.!?]+[.!?]+["”’)]*|[^.!?]+$/g) || [];
  }
  /* Reads the card, then plays the call; done() when the call has finished.
     Returns false when this screen is not speaking (sound off, not yet
     allowed, or quiet hours): the card then times itself. */
  function sayBird(b, done) {
    hush();
    if (!voiceOn || !voiceReady || voiceQuiet()) { return false; }
    var token = voiceToken;
    setTimeout(function () {
      if (token !== voiceToken) { return; }
      if (b.vox) {
        playClip(b.life ? 'sounds/voice/_alert.mp3' : 'sounds/voice/_today.mp3', token, function () {
          setTimeout(function () {
            playClip(b.vox, token, function () { setTimeout(function () { playCall(b, token, done); }, 600); });
          }, 450);
        });
        return;
      }
      var lines = [b.life ? 'New bird alert.' : 'A new bird today.', b.name + '.'].concat(factLines(b.fact).map(function (t) { return t.trim(); }));
      if (canSpeak) { sayLines(lines, token, function () { setTimeout(function () { playCall(b, token, done); }, 500); }); }
      else { playCall(b, token, done); }
    }, VOICE_DELAY_MS);
    return true;
  }
  function greetVoice() {
    voiceGreeted = true;
    hush();
    var token = voiceToken, a = new Audio(absImg('sounds/voice/_on.mp3')), fell = false;
    function fallback() {
      if (fell || token !== voiceToken || !canSpeak) { return; } fell = true;
      sayLines(['Sound is on.', 'I\u2019ll tell you quietly when a new bird arrives.'], token);
    }
    voxAudio = a;
    a.addEventListener('error', fallback);
    var p = a.play();
    if (p && p.catch) { p.catch(fallback); }
  }
  function wakeVoice() {
    if (voiceReady) { return; }
    voiceReady = true; voiceSince = Date.now(); drawVoice();
    if (canSpeak) { try { speechSynthesis.getVoices(); } catch (e) {} }
  }
  ['pointerdown', 'keydown', 'touchend', 'click'].forEach(function (ev) {
    document.addEventListener(ev, wakeVoice, true);
  });
  vbtn.addEventListener('click', function (e) {
    e.stopPropagation();
    if (voiceOn && !voiceGreeted) { greetVoice(); }
    else {
      voiceOn = !voiceOn;
      try { if (voiceOn) { localStorage.removeItem('bb-voice'); } else { localStorage.setItem('bb-voice', 'off'); } } catch (e2) {}
      if (voiceOn) { greetVoice(); } else { hush(); }
    }
    drawVoice();
  });
  drawVoice();
  function drawView() {
    var bs = $('view').querySelectorAll('button');
    for (var i = 0; i < bs.length; i++) { bs[i].setAttribute('aria-pressed', bs[i].getAttribute('data-v') === VIEW ? 'true' : 'false'); }
    document.title = VIEW === 'hour' ? 'Birds heard this hour' : 'Birds heard today';
  }
  function setView(v) {
    if (v === VIEW) { return; }
    VIEW = v;
    try { localStorage.setItem('bb-view', v); } catch (e) {}
    drawView(); FIT = 1; build(); header();
    document.body.classList.add('intro');
    setTimeout(function () { document.body.classList.remove('intro'); }, 3500);
  }
  $('view').addEventListener('click', function (e) {
    var b = e.target.closest ? e.target.closest('button') : null;
    if (b) { setView(b.getAttribute('data-v')); }
  });
  /* Today / This hour picked in another window of the same browser (say the
     PC's own window while this one is cast to the TV): follow it. */
  window.addEventListener('storage', function (e) {
    if (e.key === 'bb-view' && (e.newValue === 'hour' || e.newValue === 'today')) { setView(e.newValue); }
  });
  drawView();
  /* On the hour, "This hour" clears and starts over. */
  setInterval(function () {
    var h = new Date().getHours();
    if (h === viewHour) { return; }
    viewHour = h;
    if (VIEW === 'hour' && !heroOn() && !modal.classList.contains('open')) {
      FIT = 1; build(); header();
      stage.classList.remove('swap'); void stage.offsetWidth; stage.classList.add('swap');
    } else { header(); }
  }, 20000);

  /* ---- Listening: is BirdNET using the backyard mic? ----
     The board server on the PC says whether BirdNET-Go is running, and a page it
     serves can switch it on or off (the button next to the clock). The public
     copy only shows it. */
  (function () {
    var ib = $('ibtn'), cr = $('credits');
    if (!ib || !cr) { return; }
    function setOpen(on) { cr.classList.toggle('open', on); cr.setAttribute('aria-hidden', on ? 'false' : 'true'); ib.setAttribute('aria-expanded', on ? 'true' : 'false'); }
    ib.addEventListener('click', function (e) { e.stopPropagation(); setOpen(!cr.classList.contains('open')); });
    document.addEventListener('click', function (e) { if (cr.classList.contains('open') && !cr.contains(e.target)) { setOpen(false); } });
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape') { setOpen(false); } });
  })();
  var lbtn = $('lbtn'), lpanel = $('listen'), LISTEN = D.listen || null, listenWant = null, listenUntil = 0,
      listenErr = '', listenPoll = null;
  var CAN_SWITCH = API === '';
  function clockAt(t) {
    var d = new Date(t * 1000), h = d.getHours(), m = d.getMinutes();
    return (h % 12 || 12) + ':' + (m < 10 ? '0' : '') + m + (h < 12 ? ' AM' : ' PM');
  }
  function listenState() {
    if (!LISTEN || !LISTEN.state) { return null; }
    if (listenWant !== null && Date.now() < listenUntil) {
      var done = listenWant ? LISTEN.state === 'on' : LISTEN.state === 'off';
      if (!done) { return listenWant ? 'starting' : 'stopping'; }
    }
    return LISTEN.state;
  }
  function drawListen() {
    var st = listenState();
    if (!st) { lbtn.hidden = true; return; }
    lbtn.hidden = false;
    lbtn.className = 'lbtn ' + st;
    var label = { on: 'Listening', starting: 'Starting…', stopping: 'Stopping…', off: 'Mic off' }[st] || 'Mic off';
    $('lbtn-t').textContent = label;
    lbtn.setAttribute('aria-label', label);
    var since = LISTEN.since ? ' since ' + clockAt(LISTEN.since) : '', go = $('l-go'), title, body;
    if (st === 'on') {
      title = 'Listening'; body = 'BirdNET is listening through the backyard mic' + since + '.';
      go.textContent = 'Stop listening'; go.className = 'l-go quiet';
    } else if (st === 'starting') {
      title = 'Starting…'; body = 'BirdNET is getting the mic ready. This takes about half a minute.';
    } else if (st === 'stopping') {
      title = 'Stopping…'; body = 'Turning the mic off.';
    } else {
      title = 'The mic is off'; body = (since ? 'Off' + since + '. ' : '') + 'Put the mic outside, then start listening.';
      go.textContent = 'Start listening'; go.className = 'l-go';
    }
    if (!CAN_SWITCH) { body += ' You can switch it on or off from a screen at home.'; }
    if (listenErr) { body = listenErr; }
    $('l-title').textContent = title; $('l-body').textContent = body;
    go.hidden = !CAN_SWITCH || st === 'starting' || st === 'stopping';
  }
  function takeListen(L) {
    var was = LISTEN && LISTEN.state;
    LISTEN = L;
    if (listenWant !== null && (Date.now() >= listenUntil || (listenWant ? L.state === 'on' : L.state === 'off'))) { listenWant = null; }
    drawListen();
    if (was && was !== L.state && !shown().length) { build(); }
  }
  function openListen() { listenErr = ''; drawListen(); lpanel.classList.add('open'); lpanel.setAttribute('aria-hidden', 'false'); lbtn.setAttribute('aria-expanded', 'true'); }
  function closeListen() { lpanel.classList.remove('open'); lpanel.setAttribute('aria-hidden', 'true'); lbtn.setAttribute('aria-expanded', 'false'); }
  function listenOpen() { return lpanel.classList.contains('open'); }
  function pollListen(n) {
    clearTimeout(listenPoll);
    if (n <= 0 || listenWant === null) { return; }
    listenPoll = setTimeout(function () {
      fetch(API + '/api/listen', { cache: 'no-store' }).then(function (r) { return r.json(); })
        .then(function (L) { takeListen(L); pollListen(n - 1); })
        .catch(function () { pollListen(n - 1); });
    }, 1500);
  }
  function setListen(on) {
    listenErr = ''; listenWant = on; listenUntil = Date.now() + 60000; drawListen();
    fetch(API + '/api/listen', { method: 'POST', cache: 'no-store',
      headers: { 'Content-Type': 'application/json', 'X-Bird-Station': '1' }, body: JSON.stringify({ on: on }) })
      .then(function (r) { if (!r.ok) { throw new Error('http ' + r.status); } return r.json(); })
      .then(function (L) { takeListen(L); pollListen(40); })
      .catch(function () {
        listenWant = null;
        listenErr = 'The board could not switch BirdNET on or off from here. Do it on the computer that runs BirdNET-Go.';
        drawListen();
      });
  }
  lbtn.addEventListener('click', function (e) { e.stopPropagation(); if (listenOpen()) { closeListen(); } else { closeMusic(); openListen(); } });
  $('l-x').addEventListener('click', closeListen);
  $('l-go').addEventListener('click', function () {
    var st = listenState();
    if (st === 'on') { setListen(false); } else if (st === 'off') { setListen(true); }
  });
  document.addEventListener('pointerdown', function (e) {
    if (listenOpen() && !lpanel.contains(e.target) && !lbtn.contains(e.target)) { closeListen(); }
  });
  drawListen();
  /* ---- Live updates: ask the PC every few seconds; a new bird announces itself ---- */
  var seenKey = 'bb-seen-' + D.date, seen = {};
  try {
    var raw = localStorage.getItem(seenKey);
    if (raw) { seen = JSON.parse(raw) || {}; }
    else { D.birds.forEach(function (b) { seen[b.name] = 1; }); localStorage.setItem(seenKey, JSON.stringify(seen)); }
  } catch (e) { D.birds.forEach(function (b) { seen[b.name] = 1; }); }
  function saveSeen() { try { localStorage.setItem(seenKey, JSON.stringify(seen)); } catch (e) {} }

  function showBanner(list) {
    if (!list.length) { return; }
    var banner = $('banner'), names = list.map(function (b) { return b.name; });
    var blank = list.some(function (b) { return b.ph; });
    banner.textContent = (names.length === 1 ? 'New bird: ' : 'New birds: ') + names.join(', ') +
      (blank ? ' \u2013 no picture yet' : '');
    banner.classList.add('on');
    clearTimeout(bannerTimer);
    bannerTimer = setTimeout(function () { banner.classList.remove('on'); }, 11000);
  }
  /* ---- The full-screen card for a new bird ----
     A bird heard for the first time today fills the screen with its picture, its
     name and a fun fact, then steps aside and lands on the board. Short: with
     sound on, the voice reads the fact, the bird calls (up to 12 s), a short
     pause, and the card goes. With sound off it stays about as long as the fact
     takes to read (12-24 s). A first-ever bird gets the filled stamp. Several at
     once take turns. Tap, click or Esc closes it (and skips the rest of the
     queue). ?newbird=off goes back to the small banner on one screen;
     ?newbird=on turns the card back on. */
  var HERO_BEAT_MS = 2500, HERO_MIN_MS = 9000, heroTalking = false;
  var hero = $('hero'), hstage = $('h-stage'), heroQ = [], heroNow = null, heroTimer = null,
      heroOut = null, hintTimer = null, hTail = null, hHead = null,
      heroStart = 0, heroEnd = 0, heroPlan = 0, heroOff = false;
  try {
    var nbq = /[?&]newbird=(on|off)/.exec(location.search);
    if (nbq) { if (nbq[1] === 'off') { localStorage.setItem('bb-hero', '0'); } else { localStorage.removeItem('bb-hero'); } }
    heroOff = localStorage.getItem('bb-hero') === '0';
  } catch (e) { /* storage blocked: the card stays on */ }
  function heroOn() { return hero.classList.contains('on'); }
  function heroWords(b) { return ((b.name || '') + ' ' + (b.fact || '')).split(/\s+/).length; }
  /* No sound on this screen: about as long as the card takes to read. */
  function heroRead(b) {
    var ms = Math.max(12000, Math.min(24000, 5000 + heroWords(b) * 300));
    if (heroQ.length) { ms = Math.max(HERO_MIN_MS, ms * 0.7); }
    return ms + (b.life ? 3000 : 0);
  }
  /* Sound on: a guess at fact + call, only for the time bar (and as a safety
     net); the card really ends when the call has finished. */
  function heroTalk(b) { return VOICE_DELAY_MS + 2500 + heroWords(b) * 420 + (b.snd ? CALL_MAX_MS : 0) + HERO_BEAT_MS; }
  function fillHero(b) {
    clearInterval(hTail); clearInterval(hHead); hstage.innerHTML = '';
    hero.style.background = b.anim ? b.anim.bg : '';
    hstage.classList.toggle('plate', !!b.anim);
    hstage.style.setProperty('--plate', b.anim ? b.anim.bg : 'transparent');
    if (b.anim) {
      var base = new Image(); base.className = 'main'; base.alt = b.name; base.src = b.anim.base; hstage.appendChild(base);
      var t = layerImg(b.anim.tail, b.anim.tailGeom, 'tail'), h = layerImg(b.anim.head, b.anim.headGeom, 'head');
      hstage.appendChild(t); hstage.appendChild(h);
      if (!reduce) {
        setTimeout(function () { once(t, 'flick-now'); }, 1800);
        setTimeout(function () { once(h, 'twitch-now'); }, 2700);
        hTail = setInterval(function () { once(t, 'flick-now'); }, 3500);
        hHead = setInterval(function () { once(h, 'twitch-now'); }, 4500);
      }
    } else if (b.ph) { hstage.appendChild(phArt()); }
    else { var m = new Image(); m.className = 'main'; m.alt = b.name; m.onload = fitHero; m.src = absImg(b.img); fade(m, b); hstage.appendChild(m); }
    hero.classList.toggle('life', !!b.life);
    $('h-stamp').textContent = b.life ? 'New bird alert' : 'New today';
    $('h-name').textContent = b.name;
    $('h-sci').textContent = (b.sci && b.sci !== b.name) ? b.sci : '';
    $('h-fact').textContent = b.fact || '';
    $('h-meta').textContent = (b.life ? 'First time heard here, at ' : 'Heard at ') + b.first + '.' +
      (b.ph ? ' There is no picture for this bird yet.' : '') +
      (b.sndby ? ' Call: ' + b.sndby + '.' : '');
  }
  /* Whatever the screen shape, the picture and the words must both fit: shrink them
     together, a little at a time, until nothing runs past the top or bottom. */
  function fitHero() {
    if (!heroOn()) { return; }
    var hs = 1, vh = window.innerHeight, m = vh * 0.025, art = hero.querySelector('.h-art'), txt = hero.querySelector('.h-text');
    hero.style.setProperty('--hs', '1');
    for (var i = 0; i < 10; i++) {
      var top = Math.min(art.offsetTop, txt.offsetTop);
      var bot = Math.max(art.offsetTop + art.offsetHeight, txt.offsetTop + txt.offsetHeight);
      if (top >= m && bot <= vh - m) { break; }
      hs -= 0.07; hero.style.setProperty('--hs', hs.toFixed(2));
    }
  }
  window.addEventListener('resize', function () { if (heroOn()) { fitHero(); } });
  function setHeroEnd(t, fresh) {
    var now = Date.now(), bar = $('h-time');
    var cur = fresh ? 1 : Math.max(0, Math.min(1, (heroEnd - now) / Math.max(1, heroEnd - heroPlan)));
    heroEnd = t; heroPlan = now;
    bar.style.transition = 'none'; bar.style.transform = 'scaleX(' + cur + ')';
    void bar.offsetWidth;
    bar.style.transition = 'transform ' + Math.max(0, t - now) + 'ms linear';
    bar.style.transform = 'scaleX(0)';
    clearTimeout(heroTimer);
    heroTimer = setTimeout(function () { closeHero(false); }, Math.max(0, t - now));
  }
  function showHero(b) {
    stopModalCall();
    heroNow = b; fillHero(b);
    clearTimeout(heroOut);
    hero.classList.add('on');
    void hero.offsetWidth;
    fitHero();
    hero.classList.add('in');
    heroStart = Date.now();
    var talking = heroTalking = sayBird(b, function () {
      if (heroNow !== b) { return; }
      heroTalking = false;
      setHeroEnd(Math.max(Date.now() + (heroQ.length ? 1200 : HERO_BEAT_MS), heroStart + HERO_MIN_MS), false);
    });
    setHeroEnd(heroStart + (talking ? heroTalk(b) + 8000 : heroRead(b)), true);
    $('h-hint').classList.remove('quiet');
    clearTimeout(hintTimer);
    hintTimer = setTimeout(function () { $('h-hint').classList.add('quiet'); }, 9000);
  }
  function nextHero() { var b = heroQ.shift(); if (b) { showHero(b); } }
  /* After the card: put the bird back on the board where it belongs. */
  function pulse(names) {
    var first = true;
    names.forEach(function (n) {
      var els = stage.querySelectorAll('.bird');
      for (var i = 0; i < els.length; i++) {
        if (els[i].getAttribute('data-name') !== n) { continue; }
        if (first) {
          for (var k = 0; k < pages.length; k++) { if (pages[k].contains(els[i])) { show(k); break; } }
          restartAuto(); first = false;
        }
        els[i].classList.remove('arrive'); void els[i].offsetWidth; els[i].classList.add('arrive');
        (function (el) { setTimeout(function () { el.classList.remove('arrive'); }, 9000); })(els[i]);
      }
    });
  }
  function closeHero(user) {
    var skipped = [];
    if (user) { hush(); }
    if (user) { skipped = heroQ.map(function (q) { return q.name; }); heroQ.length = 0; }
    if (!heroNow) { return; }
    var gone = [heroNow.name].concat(skipped);
    heroNow = null;
    clearTimeout(heroTimer); clearTimeout(hintTimer);
    hero.classList.remove('in');
    clearTimeout(heroOut);
    heroOut = setTimeout(function () {
      if (heroQ.length) { nextHero(); return; }
      hero.classList.remove('on'); hstage.innerHTML = ''; hero.style.background = '';
      clearInterval(hTail); clearInterval(hHead);
      pulse(gone);
    }, reduce ? 60 : 650);
  }
  function enqueueHero(list) {
    list.forEach(function (b) {
      if (b.life) {
        var i = 0; while (i < heroQ.length && heroQ[i].life) { i++; }
        heroQ.splice(i, 0, b);
      } else { heroQ.push(b); }
    });
    if (!heroOn()) { nextHero(); return; }
    if (heroNow && !heroTalking) {   /* a silent card is up: the next one follows soon */
      var cap = Math.max(heroStart + HERO_MIN_MS, Date.now() + 4000);
      if (heroEnd > cap) { setHeroEnd(cap, false); }
    }
  }
  hero.addEventListener('click', function () { closeHero(true); });
  /* ?demo shows the card for the newest bird on the board (?demo=jay picks by name;
     add &life for the first-ever look) so you can see it without waiting for a bird. */
  var dq = /[?&]demo(?:=([^&#]*))?/.exec(location.search);
  if (dq && D.birds.length) {
    setTimeout(function () {
      var want = decodeURIComponent((dq[1] || '').replace(/\+/g, ' ')).toLowerCase(), pick = D.birds[D.birds.length - 1];
      if (want) { D.birds.forEach(function (b) { if (b.name.toLowerCase().indexOf(want) >= 0) { pick = b; } }); }
      var demo = {}; for (var k in pick) { demo[k] = pick[k]; }
      demo.life = /[?&]life(?:&|#|$)/.test(location.search);
      enqueueHero([demo]);
    }, 1500);
  }
  function refreshCounts(b) {
    var els = stage.querySelectorAll('.bird'), k = VIEW === 'hour' ? hourCount(b) : b.n;
    for (var i = 0; i < els.length; i++) {
      if (els[i].getAttribute('data-name') === b.name) {
        els[i].setAttribute('aria-label', b.name + ', heard ' + timesWord(k));
        var c = els[i].querySelector('.cap > span');
        if (c && !b.ph) { c.textContent = 'heard ' + timesWord(k); }
      }
    }
  }
  /* The board's own code changed (a new layout was published): load it. Waits
     until nobody is touching the screen, and tries at most once every two
     minutes per version so a stale cached copy can never cause a reload loop. */
  /* A newer board is on the PC. Reload to get it, at a quiet moment. While
     Spotify is playing a reload would stop the music, so the screen shows an
     "Update ready" button instead and waits for a tap. With only the voice on,
     it reloads, and the new page keeps the voice on where the browser allows a
     page that was allowed to play sound to keep doing so after reloading. */
  var nvBtn = $('nv');
  nvBtn.addEventListener('click', function () { keepVoice(); location.reload(); });
  function keepVoice() { try { if (voiceOn && voiceReady) { sessionStorage.setItem('bb-voice-was', '1'); } } catch (e) {} }
  function newCodeReload(code) {
    if (modal.classList.contains('open') || heroOn() || Date.now() - lastTouch < 20000) { return false; }
    if (musicLoaded && Date.now() - musicSince < 43200000) { nvBtn.hidden = false; return false; }
    keepVoice();
    try {
      var last = JSON.parse(sessionStorage.getItem('bb-code') || 'null');
      if (last && last.c === code && Date.now() - last.t < 120000) { return false; }
      sessionStorage.setItem('bb-code', JSON.stringify({ c: code, t: Date.now() }));
    } catch (e) { /* storage blocked: still reload, once per page load */
      if (codeTried === code) { return false; }
      codeTried = code;
    }
    location.reload();
    return true;
  }
  var codeTried = '', dateTried = '';
  /* The day changed. Reload to get the new day's page, but only once per day change
     (per ten minutes): an old saved copy that reloads into itself would otherwise
     reload forever. If the reload did not help, apply() rolls the day over in place. */
  function dateReload(date) {
    if (musicHold()) { return false; }                 /* roll the day over in place instead */
    try {
      var last = JSON.parse(sessionStorage.getItem('bb-date') || 'null');
      if (last && last.d === date && Date.now() - last.t < 600000) { return false; }
      sessionStorage.setItem('bb-date', JSON.stringify({ d: date, t: Date.now() }));
    } catch (e) {
      if (dateTried === date) { return false; }
      dateTried = date;
    }
    location.reload();
    return true;
  }
  function apply(P) {
    liveOK = true;
    var rolled = false;
    if (P.date !== D.date) {
      if (dateReload(P.date)) { return; }
      D.date = P.date; $('date').textContent = P.date; rolled = true;
      seenKey = 'bb-seen-' + D.date; seen = {};
      try { var rs = localStorage.getItem(seenKey); if (rs) { seen = JSON.parse(rs) || {}; } } catch (e) {}
    }
    if (P.code && D.code && P.code !== D.code && newCodeReload(P.code)) { return; }
    if (modal.classList.contains('open') && !rolled) { return; }
    var byName = {}, now = Date.now() / 1000, announce = [], redraw = false, fresh = [];
    D.birds.forEach(function (b) { if (!rolled) { byName[b.name] = b; } });
    var next = P.birds.map(function (nb) {
      var old = byName[nb.name];
      /* same bird, same picture: keep it and just update the count. A new
         picture (v changes when its cutout file is replaced) redraws it. */
      if (old && !!old.ph === !!nb.ph && (!old.v || !nb.v || old.v === nb.v)) {
        if (old.n !== nb.n) {
          if (nb.n > old.n) { heardAgain(nb.name); }
          old.n = nb.n; old.count = 'heard ' + timesWord(nb.n);
          old.last = nb.last; old.mins = nb.mins; refreshCounts(old);
        }
        return old;
      }
      nb.count = 'heard ' + timesWord(nb.n);
      nb.img = absImg(nb.img);
      redraw = true; fresh.push(nb);
      if (old) { arriveSet[nb.name] = 1; }              /* its picture just arrived */
      else if (!seen[nb.name] && nb.ts > now - 600) { announce.push(nb); if (heroOff) { arriveSet[nb.name] = 1; } }
      seen[nb.name] = 1;
      return nb;
    });
    if (next.length !== D.birds.length || rolled) { redraw = true; }
    D.updated = P.updated; D.sun = P.sun;
    if ('wx' in P) { D.wx = P.wx; weather(P.wx); }
    if (VIEW === 'hour' && !redraw) {
      /* This hour: a bird heard earlier today but not yet this hour lands now. */
      hourBirds().forEach(function (b) { if (!HOUR_SHOWN[b.name]) { arriveSet[b.name] = 1; redraw = true; } });
    }
    if (P.listen) { takeListen(P.listen); }
    if (!redraw) { header(); return; }
    var todo = fresh.filter(function (b) { return !b.ph && b.img; }), left = todo.length, done = false;
    function go() {
      if (done) { return; }
      done = true;
      D.birds = next; header(); saveSeen(); setTimeout(singing, 0);
      build();
      stage.classList.remove('swap'); void stage.offsetWidth; stage.classList.add('swap');
      for (var k = 0; k < pages.length; k++) { if (pages[k].querySelector('.arrive')) { show(k); break; } }
      if (heroOff) { showBanner(announce); } else { enqueueHero(announce); }
      setTimeout(function () {
        arriveSet = {};
        var els = stage.querySelectorAll('.arrive');
        for (var i = 0; i < els.length; i++) { els[i].classList.remove('arrive'); }
      }, 14000);
    }
    if (!left) { go(); return; }
    todo.forEach(function (b) {
      var im = new Image();
      im.onload = im.onerror = function () { if (--left === 0) { go(); } };
      im.src = b.img;
    });
    setTimeout(go, 4000);
  }
  function poll() {
    if (document.hidden || Date.now() < liveOff) { return; }
    fetch(LIVE_URL, { cache: 'no-store' })
      .then(function (r) { if (!r.ok) { throw new Error('http ' + r.status); } return r.json(); })
      .then(function (P) { liveFails = 0; apply(P); })
      .catch(function () {
        if (liveOK) { liveOK = false; header(); }
        if (++liveFails >= 3) { liveOff = Date.now() + 600000; liveFails = 0; }
      });
  }
  if (window.fetch) {
    setInterval(poll, 8000);
    setTimeout(poll, 1500);
    document.addEventListener('visibilitychange', function () { if (!document.hidden) { poll(); } });
  }
  /* Without live updates, reload every few minutes while nobody is touching it;
     with them, only now and then so the page itself stays fresh. */
  setInterval(function () {
    var limit = liveOK ? 3600000 : 300000;
    if (!modal.classList.contains('open') && !heroOn() && !musicHold() && Date.now() - lastTouch > 90000 &&
        Date.now() - loadedAt > limit) { location.reload(); }
  }, 60000);
})();
"""

# ---- Weather corner ---------------------------------------------------------
# Temperature now plus a small painted picture of the day's expected weather,
# beside the date. Forecast from Open-Meteo (free, no key) for the backyard
# (the same spot BirdNET-Go is set to). Kept in weather.json next to this file
# and refreshed in the background every 30 minutes, so the birds never wait
# on it. If the forecast can't be reached the corner simply stays hidden.
WX_LAT, WX_LON = SET["lat"], SET["lon"]   # from settings.ini; blank hides the weather
WX_FILE = "weather.json"
WX_FRESH = 30 * 60            # refresh after this many seconds
WX_KEEP = 3 * 3600            # show a saved forecast at most this old
WX_RETRY = 10 * 60            # after a failed fetch, wait this long
_wx = {"busy": False, "tried": 0.0}
import time as _wxclock


def wx_kind(code, is_day):
    """WMO weather code -> one of our pictures."""
    code = int(code)
    if code in (0, 1):
        kind = "sunny"
    elif code == 2:
        kind = "partly"
    elif code == 3:
        kind = "cloudy"
    elif code in (45, 48):
        kind = "fog"
    elif code in (71, 73, 75, 77, 85, 86):
        kind = "snow"
    elif code >= 95:
        kind = "storms"
    elif 51 <= code <= 67 or 80 <= code <= 82:
        kind = "rain"
    else:
        kind = "cloudy"
    if not is_day and kind in ("sunny", "partly"):
        kind = "night"
    return kind


WX_WORDS = {"sunny": "Sunny", "partly": "Partly cloudy", "cloudy": "Cloudy", "fog": "Fog",
            "rain": "Rain", "snow": "Snow", "storms": "Thunderstorms", "night": "Clear tonight"}


def wx_fetch(path):
    import urllib.request
    url = ("https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s"
           "&current=temperature_2m,is_day&daily=weather_code,temperature_2m_max,temperature_2m_min"
           "&temperature_unit=%s&timezone=auto&forecast_days=1"
           % (WX_LAT, WX_LON, "celsius" if SET.get("units") == "C" else "fahrenheit"))
    req = urllib.request.Request(url, headers={"User-Agent": "bird-board"})
    with urllib.request.urlopen(req, timeout=8) as r:
        js = json.loads(r.read().decode("utf-8"))
    cur, day = js["current"], js["daily"]
    kind = wx_kind(day["weather_code"][0], cur.get("is_day", 1))
    out = {"t": int(round(cur["temperature_2m"])), "kind": kind, "word": WX_WORDS[kind],
           "hi": int(round(day["temperature_2m_max"][0])), "lo": int(round(day["temperature_2m_min"][0])),
           "at": int(_wxclock.time())}
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f)
    os.replace(tmp, path)
    return out


def _wx_bg(path):
    try:
        wx_fetch(path)
    except Exception:
        pass
    finally:
        _wx["busy"] = False


def weather_now(folder, wait=False):
    """The saved forecast ({t, kind, word, hi, lo, at}) or None. Starts a
    background refresh when it is old; wait=True fetches right here instead."""
    if WX_LAT is None or WX_LON is None:
        return None
    path = os.path.join(folder, WX_FILE)
    data = None
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = None
    now = _wxclock.time()
    age = now - data["at"] if data else 1e9
    if age > WX_FRESH and not _wx["busy"] and now - _wx["tried"] > WX_RETRY:
        _wx["tried"] = now
        if wait:
            try:
                data, age = wx_fetch(path), 0
            except Exception:
                pass
        else:
            import threading
            _wx["busy"] = True
            threading.Thread(target=_wx_bg, args=(path,), daemon=True).start()
    if not data or age > WX_KEEP or data.get("kind") not in WX_WORDS:
        return None
    return {k: data[k] for k in ("t", "kind", "word", "hi", "lo")}


def _wx_pictures():
    """Hidden SVG with the painted weather pictures as symbols (#wx-<kind>)."""
    def cloud(grad, tx=0, ty=0, s=1, shade="#7d8794", top=.55):
        return ('<g transform="translate(%s %s) scale(%s)">'
                '<use href="#wxcl" fill="%s" opacity=".22" transform="translate(1 3)" filter="url(#wxsoft)"/>'
                '<g filter="url(#wxcloud)"><use href="#wxcl" fill="url(#%s)"/>'
                '<use href="#wxbelly" fill="%s" opacity=".18"/>'
                '<use href="#wxtop" fill="#fff" opacity="%s"/></g></g>') % (tx, ty, s, shade, grad, shade, top)

    def sun(cx, cy, r):
        return ('<circle cx="%s" cy="%s" r="%s" fill="url(#wxhalo)" filter="url(#wxsoft)"/>'
                '<circle cx="%s" cy="%s" r="%s" fill="url(#wxhalo2)" filter="url(#wxsoft)"/>'
                '<g filter="url(#wxsunf)"><circle cx="%s" cy="%s" r="%s" fill="url(#wxsun)"/>'
                '<circle cx="%s" cy="%s" r="%s" fill="#fff7d6" opacity=".45" filter="url(#wxsoft)"/></g>'
                ) % (cx, cy, r * 2.5, cx, cy, r * 1.45, cx, cy, r,
                     round(cx - r * .25, 2), round(cy - r * .3, 2), r * .5)

    def streaks(pts):
        return ('<g filter="url(#wxmist2)" stroke="url(#wxrain)" stroke-linecap="round">' +
                "".join('<line x1="%s" y1="%s" x2="%.1f" y2="%.1f" stroke-width="%s"/>'
                        % (x, y, x - l * .3, y + l, w) for x, y, l, w in pts) + "</g>")

    def snow(pts):
        return ('<g filter="url(#wxmist2)">' +
                "".join('<circle cx="%s" cy="%s" r="%s" fill="url(#wxflake)"/>' % p for p in pts) + "</g>")

    bolt = "M35 39l-5 8.5l4.2.4l-4.6 9.8l9.8-12.2l-4.6-.2l3.6-6.3z"
    art = {
        "sunny": sun(32, 32, 13.5),
        "partly": sun(24, 22, 10) + cloud("wxcgL", 5, 8, .92),
        "cloudy": cloud("wxcgM", -9, -8, .8, "#7d8794", .35) + cloud("wxcgL", 2, 2),
        "rain": cloud("wxcgD", 0, -7, 1, "#5f6a77", .4) + streaks(
            [(22, 44, 8, 1.4), (27, 47, 11, 1.2), (32, 44, 9, 1.5), (37, 46, 12, 1.2),
             (42, 44, 8, 1.4), (47, 46, 7, 1.1), (30, 56, 6, 1.1), (40, 57, 5, 1)]),
        "storms": cloud("wxcgS", 0, -8, 1, "#3f4752", .28) +
            '<path d="%s" fill="#f8de8a" opacity=".55" filter="url(#wxsoft)"/>' % bolt +
            '<g filter="url(#wxwc)"><path d="%s" fill="url(#wxbolt)"/></g>' % bolt +
            streaks([(22, 44, 7, 1.1), (45, 44, 8, 1.1), (26, 54, 5, 1)]),
        "snow": cloud("wxcgM", 0, -7, 1, "#7d8794", .45) + snow(
            [(21, 47, 1.8), (27, 52, 1.3), (33, 47, 2.1), (39, 53, 1.6), (45, 47, 1.7),
             (24, 58, 1.5), (31, 60, 1.9), (37, 58, 1.2), (43, 60, 1.6), (49, 54, 1.2)]),
        "fog": cloud("wxcgL", 0, -10, 1, "#8b939c", .35) +
            '<g filter="url(#wxmist)" stroke-linecap="round" fill="none">'
            '<path d="M8 43h46" stroke="#c6cace" stroke-width="5" opacity=".6"/>'
            '<path d="M14 50h40" stroke="#ced2d5" stroke-width="5" opacity=".5"/>'
            '<path d="M9 57h34" stroke="#d7d9db" stroke-width="5" opacity=".42"/></g>',
        "night": '<circle cx="34" cy="31" r="25" fill="url(#wxmoonhalo)" filter="url(#wxsoft)"/>'
            '<g filter="url(#wxwc)"><path d="M39 11a20 20 0 1 0 15.5 30.5a15.5 15.5 0 1 1-15.5-30.5z" fill="url(#wxmoon)"/>'
            '<g fill="#c9ad66" filter="url(#wxsoft2)"><ellipse cx="27" cy="38" rx="3.4" ry="2.4" opacity=".35"/>'
            '<ellipse cx="23" cy="26" rx="2.2" ry="1.6" opacity=".3"/><ellipse cx="33" cy="47" rx="2.6" ry="1.5" opacity=".28"/></g></g>'
            '<g fill="#efe1b0" filter="url(#wxsoft2)"><circle cx="14" cy="16" r="1.1"/><circle cx="51" cy="53" r=".9"/>'
            '<circle cx="21" cy="8" r=".8"/></g>',
    }
    defs = """<filter id="wxwc" x="-25%" y="-25%" width="150%" height="150%" color-interpolation-filters="sRGB">
<feTurbulence type="fractalNoise" baseFrequency="0.045" numOctaves="2" seed="4" result="t"/>
<feDisplacementMap in="SourceGraphic" in2="t" scale="2.6" xChannelSelector="R" yChannelSelector="G" result="d"/>
<feTurbulence type="fractalNoise" baseFrequency="0.55" numOctaves="2" seed="11" result="g"/>
<feColorMatrix in="g" type="matrix" values="0 0 0 0 0  0 0 0 0 0  0 0 0 0 0  0 0 0 -0.8 1.22" result="ga"/>
<feComposite in="d" in2="ga" operator="in" result="m"/>
<feMorphology in="d" operator="erode" radius="0.9" result="er"/>
<feComposite in="d" in2="er" operator="out" result="rim"/>
<feColorMatrix in="rim" type="matrix" values=".72 0 0 0 0  0 .72 0 0 0  0 0 .76 0 0  0 0 0 .5 0" result="rimd"/>
<feMerge result="mm"><feMergeNode in="m"/><feMergeNode in="rimd"/></feMerge>
<feGaussianBlur in="mm" stdDeviation="0.28"/></filter>
<filter id="wxcloud" x="-25%" y="-25%" width="150%" height="150%" color-interpolation-filters="sRGB">
<feTurbulence type="fractalNoise" baseFrequency="0.07" numOctaves="3" seed="7" result="t"/>
<feDisplacementMap in="SourceGraphic" in2="t" scale="4.2" xChannelSelector="R" yChannelSelector="G" result="d"/>
<feTurbulence type="fractalNoise" baseFrequency="0.5" numOctaves="2" seed="13" result="g"/>
<feColorMatrix in="g" type="matrix" values="0 0 0 0 0  0 0 0 0 0  0 0 0 0 0  0 0 0 -0.6 1.15" result="ga"/>
<feComposite in="d" in2="ga" operator="in" result="m"/>
<feGaussianBlur in="m" stdDeviation="0.75"/></filter>
<filter id="wxsunf" x="-30%" y="-30%" width="160%" height="160%">
<feTurbulence type="fractalNoise" baseFrequency="0.08" numOctaves="2" seed="9" result="t"/>
<feDisplacementMap in="SourceGraphic" in2="t" scale="1.6" xChannelSelector="R" yChannelSelector="G"/><feGaussianBlur stdDeviation="0.6"/></filter>
<filter id="wxmist" x="-20%" y="-60%" width="140%" height="220%">
<feTurbulence type="fractalNoise" baseFrequency="0.06 0.3" numOctaves="2" seed="2" result="t"/>
<feDisplacementMap in="SourceGraphic" in2="t" scale="3"/><feGaussianBlur stdDeviation="0.9"/></filter>
<filter id="wxmist2" x="-30%" y="-30%" width="160%" height="160%">
<feTurbulence type="fractalNoise" baseFrequency="0.3" numOctaves="1" seed="5" result="t"/>
<feDisplacementMap in="SourceGraphic" in2="t" scale="1.4"/><feGaussianBlur stdDeviation="0.45"/></filter>
<filter id="wxsoft" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="2.2"/></filter>
<filter id="wxsoft2" x="-50%" y="-50%" width="200%" height="200%"><feGaussianBlur stdDeviation="0.7"/></filter>
<g id="wxcl"><circle cx="20" cy="39.5" r="6.8"/><circle cx="25.5" cy="33" r="8"/><circle cx="33" cy="28.5" r="10.5"/><circle cx="41.5" cy="31.5" r="8"/><circle cx="47" cy="38" r="6.5"/><circle cx="38" cy="39" r="8"/><circle cx="28" cy="40" r="7.5"/><ellipse cx="33" cy="43" rx="15" ry="4"/></g>
<g id="wxtop"><ellipse cx="31" cy="24" rx="6.5" ry="3.6"/><ellipse cx="24" cy="29.5" rx="3.6" ry="2.2"/><ellipse cx="41" cy="27.5" rx="3.6" ry="2"/></g>
<g id="wxbelly"><ellipse cx="33" cy="44" rx="13" ry="3.2"/><ellipse cx="22" cy="42" rx="5" ry="2.4"/></g>
<linearGradient id="wxcgL" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#ffffff"/><stop offset=".5" stop-color="#eeede8"/><stop offset="1" stop-color="#bcc3cc"/></linearGradient>
<linearGradient id="wxcgM" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#f6f6f3"/><stop offset=".45" stop-color="#d9dcdf"/><stop offset="1" stop-color="#9ea7b2"/></linearGradient>
<linearGradient id="wxcgD" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#e9ebee"/><stop offset=".45" stop-color="#b3bbc5"/><stop offset="1" stop-color="#78838f"/></linearGradient>
<linearGradient id="wxcgS" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#c9ced6"/><stop offset=".5" stop-color="#8e98a5"/><stop offset="1" stop-color="#58626e"/></linearGradient>
<radialGradient id="wxsun" cx=".4" cy=".38" r=".7"><stop offset="0" stop-color="#fff6d2"/><stop offset=".5" stop-color="#f8d675"/><stop offset="1" stop-color="#eab04a"/></radialGradient>
<radialGradient id="wxhalo"><stop offset="0" stop-color="#f5cf6a" stop-opacity=".55"/><stop offset="1" stop-color="#f5cf6a" stop-opacity="0"/></radialGradient>
<radialGradient id="wxhalo2"><stop offset="0" stop-color="#fbe39a" stop-opacity=".7"/><stop offset="1" stop-color="#fbe39a" stop-opacity="0"/></radialGradient>
<linearGradient id="wxrain" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#6d93b3" stop-opacity=".25"/><stop offset="1" stop-color="#3d6a8a" stop-opacity=".85"/></linearGradient>
<radialGradient id="wxflake" cx=".4" cy=".4" r=".7"><stop offset="0" stop-color="#ffffff"/><stop offset=".5" stop-color="#e6eef6"/><stop offset="1" stop-color="#7f9bb8"/></radialGradient>
<linearGradient id="wxbolt" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#fdeca6"/><stop offset=".6" stop-color="#f3c552"/><stop offset="1" stop-color="#df9a33"/></linearGradient>
<radialGradient id="wxmoon" cx=".35" cy=".35" r=".8"><stop offset="0" stop-color="#fdf6dc"/><stop offset=".6" stop-color="#f1dea0"/><stop offset="1" stop-color="#d9bb6a"/></radialGradient>
<radialGradient id="wxmoonhalo"><stop offset="0" stop-color="#f3e3a8" stop-opacity=".45"/><stop offset="1" stop-color="#f3e3a8" stop-opacity="0"/></radialGradient>"""
    syms = "".join('<symbol id="wx-%s" viewBox="0 0 64 64" overflow="visible">%s</symbol>' % (k, v)
                   for k, v in art.items())
    return ('<svg class="wxdefs" width="0" height="0" aria-hidden="true" focusable="false">'
            "<defs>" + defs.replace("\n", "") + syms + "</defs></svg>")


WX_PICTURES = _wx_pictures()


PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Bird Board">
<meta name="apple-mobile-web-app-status-bar-style" content="default">
<meta name="theme-color" content="#f6f3ec">
<link rel="apple-touch-icon" href="apple-touch-icon.png">
<title>Birds heard today</title>
<style>__STYLE__</style>
</head>
<body>
__WX__
<header class="masthead">
  <div><h1 id="h1t">Heard today</h1><p class="where" id="where"></p></div>
  <div class="mast-r"><div class="wx" id="wx" hidden role="img"><svg viewBox="0 0 64 64" aria-hidden="true"><use id="wxuse" href="#wx-sunny"/></svg><span class="wx-t" id="wxt"></span></div>
  <div class="when"><p id="date"></p><p class="count" id="count"></p></div></div>
</header>
<main class="stage" id="stage" aria-label="Birds heard today"></main>
<footer class="foot">
  <div class="view" id="view" role="group" aria-label="Show birds heard"><button type="button" data-v="today" aria-pressed="true">Today</button><button type="button" data-v="hour" aria-pressed="false">This hour</button></div>
  <div class="dots" id="dots"></div>
  <div class="foot-r"><button class="lbtn nv" id="nv" type="button" hidden title="A newer version of the board is ready. Tap to load it (the music stops; start it again after).">Update ready</button><button class="lbtn" id="lbtn" type="button" hidden aria-controls="listen" aria-expanded="false"><i aria-hidden="true"></i><span id="lbtn-t">Listening</span></button><p class="upd" id="upd"></p>
    <button class="mbtn vbtn" id="vbtn" type="button" aria-label="Read new birds aloud" aria-pressed="true"><svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M4 9v6h4l5 4V5L8 9H4z"/><path class="v-on" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" d="M16 9.2a4 4 0 0 1 0 5.6M18.6 6.8a7.4 7.4 0 0 1 0 10.4"/><path class="v-off" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" d="M16.5 9.5l5 5M21.5 9.5l-5 5"/></svg></button>
    <button class="mbtn" id="mbtn" type="button" aria-label="Music" title="Music" aria-expanded="false" aria-controls="music"><svg viewBox="0 0 24 24" aria-hidden="true"><path fill="currentColor" d="M12 3v10.55c-.59-.34-1.27-.55-2-.55-2.21 0-4 1.79-4 4s1.79 4 4 4 4-1.79 4-4V7h4V3h-6z"/></svg></button>
    <button class="ibtn" id="ibtn" type="button" aria-label="About and credits" title="About and credits" aria-expanded="false" aria-controls="credits"><svg viewBox="0 0 20 20" aria-hidden="true"><circle cx="10" cy="10" r="8" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M10 9v5" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/><circle cx="10" cy="6.3" r="1" fill="currentColor"/></svg></button></div>
</footer>
<section class="credits" id="credits" aria-label="About and credits" aria-hidden="true">
  <p>Bird IDs: <a href="https://github.com/tphakala/birdnet-go" target="_blank" rel="noopener">BirdNET-Go</a> with the BirdNET model.</p>
  <p>Weather data: <a href="https://open-meteo.com/" target="_blank" rel="noopener">Open-Meteo.com</a>, <a href="https://creativecommons.org/licenses/by/4.0/" target="_blank" rel="noopener">CC BY 4.0</a>.</p>
  <p>Board and bird plates: <a href="https://github.com/joshdhill/bird-board-kit" target="_blank" rel="noopener">bird-board-kit</a>, MIT license.</p>
</section>
<section class="lpanel" id="listen" aria-label="Listening" aria-hidden="true">
  <h3><span id="l-title">Listening</span><button class="l-x" id="l-x" type="button" aria-label="Close">&times;</button></h3>
  <p id="l-body"></p>
  <button class="l-go" id="l-go" type="button" hidden></button>
</section>
<section class="music" id="music" aria-label="Music" aria-hidden="true">
  <div class="m-head"><b>Music</b><span>Spotify</span><button class="m-x" id="m-x" type="button" aria-label="Close the music panel">&times;</button></div>
  <div class="m-frame" id="m-frame"></div>
  <p class="m-note">Press play in the player. Sign in to Spotify inside it to hear full songs. Closing this panel keeps the music going.</p>
  <div class="m-chips" id="m-chips"></div>
  <form class="m-add" id="m-form"><input id="m-in" type="text" inputmode="url" autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="Paste a Spotify link" aria-label="Spotify link"><button type="submit">Play</button></form>
  <p class="m-err" id="m-err" role="alert"></p>
  <button class="m-stop" id="m-stop" type="button">Stop music</button>
</section>
<div class="modal" id="modal">
  <div class="card" id="card" role="dialog" aria-modal="true" aria-labelledby="m-name">
    <button class="close" id="close" type="button" aria-label="Close">&times;</button>
    <div class="art"><div class="mstage" id="mstage"></div></div>
    <div class="info">
      <h2 id="m-name"></h2>
      <p class="sci" id="m-sci"></p>
      <p class="n" id="m-n"></p>
      <p class="rng" id="m-rng"></p>
      <div class="m-call" id="m-call"><button class="m-play" id="m-play" type="button"><svg viewBox="0 0 24 24" aria-hidden="true"><path class="p-go" fill="currentColor" d="M8 5v14l11-7z"/><path class="p-stop" fill="currentColor" d="M7 7h10v10H7z"/></svg><span id="m-play-t">Play its call</span></button><small id="m-by"></small></div>
      <p class="note" id="m-note"></p>
      <div class="strip" id="m-strip"></div>
      <div class="strip-l" id="m-lab"></div>
      <p class="strip-t">Each mark is one time it was heard.</p>
      <div class="fix" id="m-fix" hidden>
        <button class="fix-open" id="m-fix-open" type="button" aria-expanded="false">Wrong bird? Check each recording</button>
        <div class="fix-box" id="m-fix-box" hidden>
          <p class="fix-h">Play a recording to check it. Anything marked &ldquo;Not this bird&rdquo; comes off the board and is marked as a false positive in BirdNET-Go.</p>
          <ol class="fix-list" id="m-fix-list"></ol>
          <div class="fix-all"><button type="button" id="m-fix-all"></button><button type="button" class="quiet" id="m-fix-never"></button></div>
          <p class="fix-msg" id="m-fix-msg" role="status"></p>
        </div>
      </div>
    </div>
  </div>
</div>
<div class="hero" id="hero" role="dialog" aria-modal="true" aria-labelledby="h-name">
  <button class="h-close" id="h-close" type="button" aria-label="Close">&times;</button>
  <p class="h-stamp" id="h-stamp"></p>
  <div class="h-art"><div class="h-stage" id="h-stage"></div></div>
  <div class="h-text">
    <h2 id="h-name"></h2>
    <p class="h-sci" id="h-sci"></p>
    <p class="h-fact" id="h-fact"></p>
    <p class="h-meta" id="h-meta"></p>
  </div>
  <p class="h-hint" id="h-hint">Tap to close</p>
  <i class="h-time" id="h-time"></i>
</div>
<div class="banner" id="banner" role="status" aria-live="polite"></div>
<div class="dim"></div>
<script>__SCRIPT__</script>
</body>
</html>
"""


PH_BOX = (560, 440, 470)   # width, height, bird length of the blank "no picture yet" card
PH_CM = 15                 # drawn like a mid-sized songbird


def slug(name):
    return re.sub(r"[^a-z0-9]+", "", (name or "").lower()) or "bird"


def date_label(today):
    return today.strftime("%A, %B %d").replace(" 0", " ")


def board_cm(cm):
    """Length used to size a bird on the board. Real lengths are kept up to
    46 cm; above that the extra is halved, so one eagle, heron or turkey cannot
    crowd everything else off the page (plates.json keeps the true length)."""
    return cm if cm <= 46 else 46 + (cm - 46) * 0.5


def make_entries(today, birds, plates_dir, cut_dir, embed=True):
    """One entry per species heard today. A species with no plate (or no
    picture file) gets a blank placeholder card, so a new bird always shows
    up on the board. embed=False links the pictures (cutouts/<key>.png)
    instead of embedding them; the live data feed uses that."""
    meta = load_cut_meta(cut_dir)
    now_local = to_eastern(datetime.now(timezone.utc))
    now_epoch = epoch_now()
    out = []
    for common, sci, count, first, last, times in birds:
        entry = {
            "name": common, "sci": sci or "", "n": count,
            "first": fmt_time(first), "last": fmt_time(last),
            "ts": int(now_epoch - (now_local - first).total_seconds()),
            "mins": sorted(t.hour * 60 + t.minute for t in times),
            "anim": None, "trunk": False,
        }
        hit = PLATES.get(common.lower()) or PLATE_BY_SCI.get((sci or "").lower())
        fact = fact_for(plates_dir, sci or (hit[1] if hit else ""))
        if fact:
            entry["fact"] = fact
        vox = voice_for(plates_dir, sci or (hit[1] if hit else ""))
        if vox:
            entry["vox"] = vox
        snd = sound_for(plates_dir, sci or (hit[1] if hit else ""))
        if snd:
            entry["snd"] = snd[0]
            if snd[1]:
                entry["sndby"] = snd[1]
        if common in LIFERS:
            entry["life"] = True
        art = None
        if hit is not None:
            key, plate_sci = hit
            if PLATE_VARIANTS.get(key):
                looks = [key] + sorted(PLATE_VARIANTS[key])
                key = looks[today.toordinal() % len(looks)]
            art = bird_art(key, plates_dir, cut_dir, meta, embed)
        if art is None:
            entry.update({"key": "ph-" + slug(common), "ph": True, "cm": PH_CM,
                          "img": "", "w": PH_BOX[0], "h": PH_BOX[1],
                          "len": PH_BOX[2]})
            out.append(entry)
            continue
        src, w, h, body = art
        entry.update({"key": key, "sci": sci or plate_sci,
                      "cm": board_cm(SIZE_CM.get(key, 20)), "img": src, "w": w, "h": h,
                      "len": body, "trunk": key in TRUNK_KEYS})
        try:   # picture version: lets an open board swap in new art without a reload
            entry["v"] = int(os.path.getmtime(os.path.join(cut_dir, key + ".png")))
        except OSError:
            pass
        if key in BEAK:
            entry["beak"] = BEAK[key]
        if key in MASK:
            entry["mask"] = MASK[key]
        if embed and key in ANIMATED:
            cfg = ANIMATED[key]
            base = os.path.join(plates_dir, "demo-%s-base.jpg" % key)
            tail = os.path.join(plates_dir, "demo-%s-tail.png" % key)
            head = os.path.join(plates_dir, "demo-%s-head.png" % key)
            if os.path.exists(base) and os.path.exists(tail) \
                    and os.path.exists(head):
                entry["anim"] = {
                    "base": uri(base), "tail": uri(tail, "image/png"),
                    "head": uri(head, "image/png"),
                    "tailGeom": geom(cfg["tail_bbox"], cfg["tail_pivot"]),
                    "headGeom": geom(cfg["head_bbox"], cfg["head_pivot"]),
                    "bg": cfg["bg"],
                }
        out.append(entry)
    return out


PAGE = PAGE.replace("__WX__", WX_PICTURES)

# A short stamp of the page's own code. It rides along in the page and in the
# live data, so an open page notices a newer layout and reloads itself.
CODE = hashlib.md5((PAGE + STYLE + SCRIPT).encode("utf-8")).hexdigest()[:10]


def build_page(today, birds, plates_dir, cut_dir, sun):
    """birds: [(common, sci, count, first, last, times)] -> (html, n, missing)."""
    data_birds = make_entries(today, birds, plates_dir, cut_dir, embed=True)
    missing = [b["name"] for b in data_birds if b.get("ph")]
    now_local = to_eastern(datetime.now(timezone.utc))
    payload = {
        "birds": data_birds,
        "also": [],
        "date": date_label(today),
        "where": WHERE,
        "updated": fmt_time(now_local),
        "sun": sun,
        "wx": weather_now(plates_dir),
        "code": CODE,
    }
    blob = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    html = (PAGE.replace("__STYLE__", STYLE)
                .replace("__SCRIPT__", SCRIPT.replace("__DATA__", blob)))
    return html, len(data_birds), missing


def page_now(db_path, plates_dir, cut_dir):
    """A complete, freshly built page (what the board server hands out)."""
    reload_plates_if_changed()
    IGNORED.clear()
    IGNORED.update(load_ignored(plates_dir))
    today, birds = load_today(db_path)
    sun = load_sun(db_path, today)
    return build_page(today, birds, plates_dir, cut_dir, sun)[0]


def live_payload(db_path, plates_dir, cut_dir):
    """Today's birds as JSON for the page's live updates (pictures linked)."""
    reload_plates_if_changed()
    IGNORED.clear()
    IGNORED.update(load_ignored(plates_dir))
    today, birds = load_today(db_path)
    now_local = to_eastern(datetime.now(timezone.utc))
    return {
        "birds": make_entries(today, birds, plates_dir, cut_dir, embed=False),
        "date": date_label(today),
        "where": WHERE,
        "updated": fmt_time(now_local),
        "sun": load_sun(db_path, today),
        "wx": weather_now(plates_dir),
        "code": CODE,
    }


def birdnet_listening(port=8080):
    """"on" while BirdNET-Go's own web page answers on this PC (it is listening)."""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            return "on"
    except OSError:
        return "off"


def site_files(db_path, plates_dir, cut_dir, where=""):
    """A public copy of the board for a static web host (GitHub Pages).
    Returns ({path: bytes}, signature). The page lives at index.html, the
    pictures at cutouts/<key>.png and the data at api/today.json, all linked
    with relative addresses so it works under any folder. The signature
    changes only when the birds heard change (not with the clock)."""
    global WHERE
    reload_plates_if_changed()
    IGNORED.clear()
    IGNORED.update(load_ignored(plates_dir))
    today, birds = load_today(db_path)
    now_local = to_eastern(datetime.now(timezone.utc))
    saved, WHERE = WHERE, where
    try:
        entries = make_entries(today, birds, plates_dir, cut_dir, embed=False)
    finally:
        WHERE = saved
    payload = {
        "birds": entries, "also": [], "date": date_label(today),
        "where": where, "updated": fmt_time(now_local), "sun": None,
        "wx": weather_now(plates_dir, wait=True),
        "code": CODE, "listen": {"state": birdnet_listening(), "since": None, "control": False},
    }
    blob = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    html = (PAGE.replace("__STYLE__", STYLE)
                .replace("__SCRIPT__", SCRIPT.replace("__DATA__", blob)))
    old_api = "var API = location.protocol === 'file:' ? 'http://localhost:8099' : '';"
    old_url = "var LIVE_URL = API + '/api/today';"
    if old_api not in html or old_url not in html:
        raise RuntimeError("the page script changed; update site_files()")
    html = html.replace(old_api, "var API = '.';")
    html = html.replace(old_url, "var LIVE_URL = API + '/api/today.json?t=' + "
                                 "Math.floor(Date.now() / 30000);")
    html = html.replace('<meta charset="utf-8">',
                        '<meta charset="utf-8">\n<meta name="robots" content="noindex,nofollow">', 1)
    files = {
        "index.html": html.encode("utf-8"),
        "api/today.json": json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        "robots.txt": b"User-agent: *\nDisallow: /\n",
        ".nojekyll": b"\n",
    }
    icon = os.path.join(plates_dir, "apple-touch-icon.png")
    if os.path.exists(icon):
        with open(icon, "rb") as f:
            files["apple-touch-icon.png"] = f.read()
    for name in sorted(os.listdir(cut_dir)):
        if re.match(r"^[a-z0-9]+\.png$", name):
            with open(os.path.join(cut_dir, name), "rb") as f:
                files["cutouts/" + name] = f.read()
    snd_dir = os.path.join(plates_dir, "sounds")
    if os.path.isdir(snd_dir):
        for name in sorted(os.listdir(snd_dir)):
            if re.match(r"^[a-z-]+\.mp3$", name):
                with open(os.path.join(snd_dir, name), "rb") as f:
                    files["sounds/" + name] = f.read()
        vox_dir = os.path.join(snd_dir, "voice")
        if os.path.isdir(vox_dir):
            for name in sorted(os.listdir(vox_dir)):
                if re.match(r"^[a-z_-]+\.mp3$", name):
                    with open(os.path.join(vox_dir, name), "rb") as f:
                        files["sounds/voice/" + name] = f.read()
    # (the listening state rides along as one more row, so switching the mic on or
    # off reaches the public copy promptly)
    sig = json.dumps([CODE, today.isoformat()] + [[b["name"], b["n"], b["key"], bool(b.get("ph"))]
                                                  for b in entries] +
                     [["~listen", 0, payload["listen"]["state"], False]])
    return files, sig


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(
        description="Rebuild the live daily bird board from birdnet.db.")
    parser.add_argument("--db", help="path to birdnet.db")
    parser.add_argument("--plates", default=here,
                        help="folder with the sheet-*.jpg plates")
    parser.add_argument("--cutouts", default=os.path.join(here, "cutouts"),
                        help="folder with the transparent bird cutouts")
    parser.add_argument("--out", default=os.path.join(here, "board-live.html"),
                        help="output HTML file")
    parser.add_argument("--where", default=None,
                        help="place name shown under the title (empty hides it)")
    args = parser.parse_args()
    if args.where is not None:
        global WHERE
        WHERE = args.where
    IGNORED.update(load_ignored(here))
    for problem in PLATE_PROBLEMS:
        print("WARNING: " + problem)
    if not PLATES:
        print("No birds are set up: plates.json is missing or empty.")
        return 1
    db_path, searched, walked = find_db(args.db)
    if not db_path:
        print("Could not find birdnet.db. Places searched:")
        for path in searched:
            print("  " + path)
        if walked:
            print("  (plus a full search of your user profile)")
        print("Re-run with: python build_live_board.py --db "
              "\"C:\\path\\to\\birdnet.db\"")
        return 1
    print("Database: %s" % db_path)
    today, birds = load_today(db_path)
    sun = load_sun(db_path, today)
    html, n, missing = build_page(today, birds, args.plates,
                                  args.cutouts, sun)
    # Run every minute: leave the file alone (no 7 MB rewrite) when nothing but
    # the clock changed in the last ten minutes.
    def _core(text):
        return re.sub(r'"updated": "[^"]*"', "", text)
    same = False
    try:
        if epoch_now() - os.path.getmtime(args.out) < 600:
            with open(args.out, "r", encoding="utf-8") as f:
                same = _core(f.read()) == _core(html)
    except OSError:
        same = False
    if not same:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(html)
    print("Board: %s (%d KB)%s" % (args.out, os.path.getsize(args.out) // 1024,
                                   " - unchanged" if same else ""))
    print("%s: %d species" % (today.isoformat(), n))
    for common, sci, count, first, last, _times in birds:
        print("  %s: %d time(s), first %s"
              % (common, count, fmt_time(first)))
    if missing:
        print("Heard but no plate yet (shown as blank cards): %s" % ", ".join(missing))
    return 0


if __name__ == "__main__":
    sys.exit(main())
