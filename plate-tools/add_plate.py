#!/usr/bin/env python3
"""Add (or re-cut) bird plates for the Bird Board in one run.

Runs in the sandbox, not on the PC: it needs Pillow, numpy and scipy.
It cuts each plate off its cream paper, saves cutouts/<key>.png, measures the
bird, writes the entry into plates.json, makes a contact sheet to eyeball, and
copies exactly the changed files into a stage folder ready to send to the PC.

    python3 add_plate.py spec.json [--kit DIR] [--stage DIR] [--sheet FILE]

spec.json is a list of plates:

  {"key": "catbird",                  # file name + id, lowercase letters/digits
   "common": "Gray Catbird",
   "sci": "Dumetella carolinensis",
   "cm": 22,                          # typical bill-to-tail length in cm
   "src": "/path/to/muse-plate.jpg",  # the flat plate on cream paper
   "bill": [300, 335],                # bill tip in the ORIGINAL image (x, y)
   "tail": [1555, 80],                # tail tip in the ORIGINAL image (x, y)
   "len_px": 1000,                    # instead of bill/tail: the bird's length in ORIGINAL
                                      # pixels, for birds drawn upright / head turned away
   "aliases": ["other common name"],  # optional extra names BirdNET may use
   "trunk": false,                    # optional: true for trunk-cropped plates
   "variant_of": "redwinged"}         # optional: a 2nd picture of a species that already
                                      # has one (female, winter plumage); the board
                                      # alternates between them day by day

Re-cutting art only:  {"key": "bluebird", "src": "new.jpg", "bill": [..], "tail": [..]}
Changing facts only:  {"key": "crow", "cm": 45}      (no src = no new art)
Face the other way:   {"key": "goldenkinglet", "flip": true}   (mirrors the picture that is
                      there; "flip": false puts it back. Safe to run twice. New art always
                      starts unflipped.)
Soften cut edges:     {"key": "creeper", "src": "...", "fade": [
                         {"edge": "top", "px": 100},
                         {"edge": "bottom", "px": 75, "span": [1100, 1500]}]}
                      For a trunk or branch that runs off the plate. px = how far in from
                      the picture's edge to fade (original pixels); span (optional) limits
                      the fade to that stretch of the edge (x for top/bottom, y for
                      left/right) so the bird is never touched. Baked into the picture, so
                      leave "trunk" off for these plates.
Borrow a picture:     {"key": "fishcrow", "from_plate": "crow", "flip": true}
                      (copies another plate's picture and size; handy as a stand-in until
                      a real plate arrives. Send "src" later and it is replaced.)
Paper left under a belly: {"key": "treesparrow", "src": "...", "pockets": [[600, 800], [900, 850]]}
                      [x, y] points (original pixels) inside enclosed patches of plain
                      paper that the automatic check keeps; each patch is cut away.
Branch too long:     "trim": {"below": [[0, 1110], [600, 980], [1300, 850]], "keep": [700, 1250]}
                      cuts away the branch below that line outside x 700..1250 and
                      fades the cut ends (optional "fade": pixels, default 60).
Leave out bill/tail and the tool guesses the length and says AUTO; always
check the guess on the contact sheet (red line = bill tip to tail tip).
"""
import argparse
import json
import math
import os
import re
import shutil
import sys

import numpy as np
from PIL import Image, ImageDraw
from scipy import ndimage as ndi

MAXDIM = 800


def cut(path, pockets=()):
    """Cream-paper plate -> (RGBA cutout cropped to the bird, bbox, fg mask).

    pockets: extra [x, y] points (original pixels) inside enclosed patches of
    paper the automatic check misses, e.g. under a pale belly."""
    im = Image.open(path).convert("RGB")
    a = np.asarray(im).astype(np.float32)
    H, W, _ = a.shape
    border = np.concatenate([a[:12].reshape(-1, 3), a[-12:].reshape(-1, 3),
                             a[:, :12].reshape(-1, 3), a[:, -12:].reshape(-1, 3)])
    bg = np.median(border, axis=0)
    d = np.sqrt(((a - bg) ** 2).sum(axis=2))
    cand = d < 16
    lab, _n = ndi.label(cand)
    edge_labels = set(np.unique(np.concatenate(
        [lab[0], lab[-1], lab[:, 0], lab[:, -1]]))) - {0}
    paper = np.isin(lab, list(edge_labels))
    paper = ndi.binary_opening(paper, iterations=1) | (
        paper & ~ndi.binary_dilation(~paper, iterations=2))
    # enclosed paper pockets (between legs and twig): flat, paper-coloured,
    # walled in by dark legs/twig (pale belly feathers have pale surroundings)
    flat = d < 10
    labf, nf = ndi.label(flat)
    for i in range(1, nf + 1):
        m = labf == i
        area = int(m.sum())
        if area >= 120 and i not in edge_labels and float(d[m].mean()) < 6.5 \
                and float(d[m].max()) < 10:
            ring = ndi.binary_dilation(m, iterations=5) & ~m
            ringd = d[ring]
            if np.median(ringd) > 45 and (ringd > 30).mean() > 0.5:
                paper |= m
    for px, py in pockets:
        if 0 <= py < H and 0 <= px < W and flat[int(py), int(px)]:
            paper |= labf == labf[int(py), int(px)]
        else:
            print("  pocket point %s,%s is not on plain paper; skipped" % (px, py))
    paper = ndi.binary_dilation(paper, iterations=1) & (d < 22) | paper
    fg = ~paper
    lab2, n2 = ndi.label(fg)
    sizes = ndi.sum(fg, lab2, range(1, n2 + 1))
    keep = np.zeros(n2 + 1, bool)
    big = sizes.max()
    for i, s in enumerate(sizes, 1):
        if s > 0.03 * big:
            keep[i] = True
    fg = keep[lab2]
    near_edge = ndi.binary_dilation(fg, iterations=3) & ~ndi.binary_erosion(fg, iterations=3)
    alpha = fg.astype(np.float32)
    soft = np.clip((d - 8) / (46 - 8), 0, 1)
    alpha[near_edge] = np.where(fg[near_edge], np.maximum(soft[near_edge], 0.0), 0.0)
    alpha[ndi.binary_erosion(fg, iterations=4)] = 1.0
    alpha = np.clip(ndi.gaussian_filter(alpha, 0.8), 0, 1)
    alpha[~ndi.binary_dilation(fg, iterations=3)] = 0
    al = np.maximum(alpha, 1e-3)[..., None]
    rgb = (a - (1 - al) * bg) / al
    rgb = np.where(alpha[..., None] < 0.999, np.clip(rgb, 0, 255), a)
    out = np.dstack([rgb, alpha * 255]).astype(np.uint8)
    img = Image.fromarray(out, "RGBA")
    bbox = img.getchannel("A").point(lambda v: 255 if v > 8 else 0).getbbox()
    pad = 4
    bbox = (max(0, bbox[0] - pad), max(0, bbox[1] - pad),
            min(W, bbox[2] + pad), min(H, bbox[3] + pad))
    return img.crop(bbox), bbox, fg


def trim_perch(img, bbox, fg, trim):
    """Shorten a branch that runs too far: below the line through trim["below"]
    ([[x, y], ...] in original pixels, running under the bird), keep only the
    part between trim["keep"] = [x0, x1] and fade its cut ends over
    trim.get("fade", 60) pixels. Returns the re-cropped (img, bbox, fg)."""
    pts = sorted((float(x), float(y)) for x, y in trim["below"])
    x0, x1 = trim["keep"]
    ramp = float(trim.get("fade", 60))
    a = np.asarray(img).copy()
    h, w = a.shape[:2]
    xs = np.arange(w) + bbox[0]
    line = np.interp(xs, [p[0] for p in pts], [p[1] for p in pts])
    ys = (np.arange(h) + bbox[1])[:, None]
    below = ys > line[None, :]
    keep = np.clip(np.minimum(xs - x0, x1 - xs) / ramp, 0, 1)   # 1 inside, 0 outside
    keep = keep * keep * (3 - 2 * keep)
    factor = np.where(below, keep[None, :], 1.0)
    a[..., 3] = (a[..., 3].astype(np.float32) * factor).round().astype(np.uint8)
    full = np.zeros(fg.shape, bool)
    full[bbox[1]:bbox[1] + h, bbox[0]:bbox[0] + w] = a[..., 3] > 8
    fg = fg & full
    out = Image.fromarray(a, "RGBA")
    nb = out.getchannel("A").point(lambda v: 255 if v > 8 else 0).getbbox()
    pad = 4
    nb = (max(0, nb[0] - pad), max(0, nb[1] - pad), min(w, nb[2] + pad), min(h, nb[3] + pad))
    out = out.crop(nb)
    return out, (bbox[0] + nb[0], bbox[1] + nb[1], bbox[0] + nb[2], bbox[1] + nb[3]), fg


def apply_fade(img, bbox, fade):
    """Fade the cutout's alpha to nothing at its cut edges.
    fade: [{"edge": "top|bottom|left|right", "px": N, "span": [a, b]}] in ORIGINAL
    picture pixels. span limits the fade to a stretch of that edge (x for top and
    bottom, y for left and right), also in original picture pixels."""
    a = np.asarray(img).copy()
    H, W = a.shape[:2]
    ramp = np.ones((H, W), np.float32)
    ys = np.arange(H, dtype=np.float32)[:, None] * np.ones((1, W), np.float32)
    xs = np.ones((H, 1), np.float32) * np.arange(W, dtype=np.float32)[None, :]
    for f in fade:
        e, px = f["edge"], float(f["px"])
        if e == "top":
            dist, along, off = ys + 0.5, xs, bbox[0]
        elif e == "bottom":
            dist, along, off = H - ys - 0.5, xs, bbox[0]
        elif e == "left":
            dist, along, off = xs + 0.5, ys, bbox[1]
        elif e == "right":
            dist, along, off = W - xs - 0.5, ys, bbox[1]
        else:
            raise ValueError("fade edge must be top, bottom, left or right")
        t = np.clip(dist / px, 0, 1)
        r = t * t * (3 - 2 * t)
        if f.get("span"):
            lo, hi = f["span"]
            soft = 12.0   # keep the sides of the fade band from showing a hard step
            inside = np.clip((along + off - lo) / soft, 0, 1) * np.clip((hi - (along + off)) / soft, 0, 1)
            r = 1 - inside * (1 - r)
        ramp *= r
    a[..., 3] = np.clip(a[..., 3] * ramp, 0, 255).astype(np.uint8)
    return Image.fromarray(a, "RGBA")


def auto_points(fg):
    """Best guess of (bill tip, tail tip) in full-res (x, y): the ends of the
    bird along its long axis, ignoring the twig and legs (they run off the
    plate or end on it far from the body)."""
    s = 3
    m = fg[::s, ::s]
    core = ndi.binary_opening(m, structure=np.ones((3, 3)), iterations=9)
    lab, n = ndi.label(core)
    if n == 0:
        return None
    sizes = ndi.sum(core, lab, range(1, n + 1))
    core = lab == (1 + int(np.argmax(sizes)))
    rest = m & ~ndi.binary_dilation(core, iterations=2)
    labr, nr = ndi.label(rest)
    keep = core.copy()
    H, W = m.shape
    for i in range(1, nr + 1):
        piece = labr == i
        if piece.sum() < 12:
            continue
        ys, xs = np.nonzero(piece)
        touches = ys.min() == 0 or xs.min() == 0 or ys.max() == H - 1 or xs.max() == W - 1
        if not touches:  # tail / bill: hangs off the body, does not run off the plate
            keep |= piece | (ndi.binary_dilation(piece, iterations=3) & core)
    ys, xs = np.nonzero(keep)
    pts = np.column_stack([xs, ys]).astype(float)
    c = pts.mean(axis=0)
    u, sv, vt = np.linalg.svd(pts - c, full_matrices=False)
    t = (pts - c) @ vt[0]
    p0, p1 = pts[np.argmin(t)] * s, pts[np.argmax(t)] * s
    return p0.tolist(), p1.tolist()


MASK_COLS = 32


def silhouette(img):
    """The bird's outline as a coarse grid (MASK_COLS across, rows to match the
    picture's shape): which cells hold any of the picture. The board packs birds
    by these outlines, so one bird can tuck into another's empty corners."""
    import base64
    a = np.asarray(img.convert("RGBA"))[..., 3] > 100
    H, W = a.shape
    C = MASK_COLS
    R = int(max(6, min(64, round(C * H / W))))
    ys = np.linspace(0, H, R + 1).round().astype(int)
    xs = np.linspace(0, W, C + 1).round().astype(int)
    bits = np.zeros(R * C, dtype=np.uint8)
    for r in range(R):
        for c in range(C):
            cell = a[ys[r]:ys[r + 1], xs[c]:xs[c + 1]]
            if cell.size and cell.mean() >= 0.04:
                bits[r * C + c] = 1
    return {"c": C, "r": R, "b": base64.b64encode(np.packbits(bits).tobytes()).decode("ascii")}


def load_registry(path):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return {"plates": {}}


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("spec", nargs="?", help="spec.json (leave out with --masks)")
    ap.add_argument("--masks", action="store_true",
                    help="(re)compute the outline of every plate in plates.json")
    ap.add_argument("--kit", default=os.path.dirname(here))
    ap.add_argument("--stage", help="folder to copy the changed files into")
    ap.add_argument("--sheet", help="contact sheet PNG to write")
    args = ap.parse_args()
    kit = args.kit
    reg_path = os.path.join(kit, "plates.json")
    reg = load_registry(reg_path)
    plates = reg.setdefault("plates", {})
    spec = json.load(open(args.spec, encoding="utf-8")) if args.spec else []
    if isinstance(spec, dict):
        spec = [spec]
    changed, sheet_rows, problems = [], [], []
    for s in spec:
        key = s.get("key", "")
        if not re.fullmatch(r"[a-z0-9]+", key):
            problems.append("bad key %r (lowercase letters and digits only)" % key)
            continue
        new = key not in plates
        e = plates.setdefault(key, {})
        for f in ("common", "sci", "cm", "aliases", "trunk", "note", "variant_of"):
            if f in s:
                e[f] = s[f]
        if new:
            miss = [f for f in ("common", "sci", "cm") if f not in e]
            if miss:
                problems.append("%s: new plate needs %s" % (key, ", ".join(miss)))
                del plates[key]
                continue
        status = "new" if new else "updated"
        if s.get("src"):
            img, bbox, fg = cut(s["src"], s.get("pockets") or ())
            if s.get("trim"):
                img, bbox, fg = trim_perch(img, bbox, fg, s["trim"])
            if s.get("fade"):
                img = apply_fade(img, bbox, s["fade"])
            scale = min(1.0, MAXDIM / max(img.size))
            small = img.resize((round(img.width * scale), round(img.height * scale)),
                               Image.LANCZOS)
            os.makedirs(os.path.join(kit, "cutouts"), exist_ok=True)
            small.save(os.path.join(kit, "cutouts", key + ".png"), optimize=True)
            changed.append(os.path.join("cutouts", key + ".png"))
            bill, tail, how = s.get("bill"), s.get("tail"), "measured"
            e.pop("beak", None)
            if bill and tail and not s.get("beak"):
                # where the music notes come out when the bird was just heard:
                # bill tip as a fraction of the cutout, and the way it faces
                e["beak"] = [round((bill[0] - bbox[0]) * scale / small.width, 3),
                             round((bill[1] - bbox[1]) * scale / small.height, 3),
                             "L" if bill[0] < tail[0] else "R"]
            if s.get("len_px"):
                e["len"] = int(round(s["len_px"] * scale))
                bill = tail = None
                how = "len_px given"
            elif not (bill and tail):
                guess = auto_points(fg)
                if guess:
                    bill, tail = guess
                    how = "AUTO (check the red line)"
                else:
                    problems.append("%s: could not guess the length; give bill and tail" % key)
                    bill = tail = None
            if s.get("len_px"):
                sheet_rows.append((key, small, None, None, how))
            elif bill and tail:
                px = math.hypot(tail[0] - bill[0], tail[1] - bill[1]) * scale
                e["len"] = int(round(px))
                ratio = e["len"] / max(small.size)
                if not 0.55 <= ratio <= 1.1:
                    problems.append("%s: length %d is %.2f of the picture's long side; "
                                    "bill/tail points look off" % (key, e["len"], ratio))
                sheet_rows.append((key, small, [(bill[0] - bbox[0]) * scale,
                                                (bill[1] - bbox[1]) * scale],
                                   [(tail[0] - bbox[0]) * scale,
                                    (tail[1] - bbox[1]) * scale], how))
            status += ", art " + how
        elif s.get("from_plate"):
            other = s["from_plate"]
            srcf = os.path.join(kit, "cutouts", other + ".png")
            if other not in plates or not os.path.exists(srcf):
                problems.append("%s: from_plate %r has no picture" % (key, other))
            else:
                os.makedirs(os.path.join(kit, "cutouts"), exist_ok=True)
                shutil.copy(srcf, os.path.join(kit, "cutouts", key + ".png"))
                e["len"] = plates[other]["len"]
                e.pop("flipped", None)
                if plates[other].get("beak"):
                    e["beak"] = list(plates[other]["beak"])
                changed.append(os.path.join("cutouts", key + ".png"))
                status += ", picture copied from " + other
        elif new:
            problems.append("%s: new plate has no src (picture)" % key)
        if s.get("src"):
            e.pop("flipped", None)
        if s.get("beak"):     # [x, y, "L"/"R"]: fractions of the cutout, set by eye
            e["beak"] = list(s["beak"])
        if "flip" in s:
            png = os.path.join(kit, "cutouts", key + ".png")
            want = bool(s["flip"])
            if not os.path.exists(png):
                problems.append("%s: nothing to flip, no picture yet" % key)
            elif want != bool(e.get("flipped")):
                im = Image.open(png).transpose(Image.FLIP_LEFT_RIGHT)
                im.save(png, optimize=True)
                if e.get("beak"):
                    bx, by, bd = e["beak"]
                    e["beak"] = [round(1 - bx, 3), by, "R" if bd == "L" else "L"]
                if png and os.path.join("cutouts", key + ".png") not in changed:
                    changed.append(os.path.join("cutouts", key + ".png"))
                status += ", flipped" if want else ", un-flipped"
            if want:
                e["flipped"] = True
            else:
                e.pop("flipped", None)
        print("%-14s %s  %s  cm=%s len=%s" % (key, status, e.get("common"),
                                              e.get("cm"), e.get("len")))
    # Every plate whose picture changed (or all, with --masks) gets a fresh outline.
    for key, e in plates.items():
        png = os.path.join(kit, "cutouts", key + ".png")
        if not os.path.exists(png):
            continue
        if args.masks or "mask" not in e or os.path.join("cutouts", key + ".png") in changed:
            e["mask"] = silhouette(Image.open(png))
    with open(reg_path, "w", encoding="utf-8") as f:
        json.dump(reg, f, indent=1, ensure_ascii=False)
        f.write("\n")
    changed.append("plates.json")
    if args.sheet and sheet_rows:
        W = 420
        rows = []
        for key, small, b, t, how in sheet_rows:
            h = round(small.height * W / small.width)
            k = W / small.width
            tiles = []
            for bgc in ((255, 255, 255), (28, 28, 30)):
                tile = Image.new("RGB", (W, h), bgc)
                tile.paste(small.resize((W, h), Image.LANCZOS), (0, 0),
                           small.resize((W, h), Image.LANCZOS).getchannel("A"))
                if bgc[0] > 200 and b is None:
                    ImageDraw.Draw(tile).text((6, 4), key + " - " + how, fill=(0, 0, 0))
                elif bgc[0] > 200:
                    dr = ImageDraw.Draw(tile)
                    dr.line([b[0] * k, b[1] * k, t[0] * k, t[1] * k], fill=(230, 30, 30), width=2)
                    for p in (b, t):
                        dr.ellipse([p[0] * k - 5, p[1] * k - 5, p[0] * k + 5, p[1] * k + 5],
                                   outline=(230, 30, 30), width=2)
                    dr.text((6, 4), key + " - " + how, fill=(0, 0, 0))
                tiles.append(tile)
            row = Image.new("RGB", (2 * W + 6, h), (120, 120, 120))
            row.paste(tiles[0], (0, 0))
            row.paste(tiles[1], (W + 6, 0))
            rows.append(row)
        sheet = Image.new("RGB", (2 * W + 6, sum(r.height + 6 for r in rows)), (120, 120, 120))
        y = 0
        for r in rows:
            sheet.paste(r, (0, y))
            y += r.height + 6
        sheet.save(args.sheet)
        print("contact sheet:", args.sheet)
    if args.stage:
        for rel in changed:
            dst = os.path.join(args.stage, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy(os.path.join(kit, rel), dst)
        print("staged in %s:" % args.stage)
        for rel in changed:
            print("   live-board-kit\\" + rel.replace("/", "\\"))
    for p in problems:
        print("PROBLEM:", p)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
