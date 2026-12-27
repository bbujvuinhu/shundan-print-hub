"""Find narrow or rescaled Code 128 strips without scaling the entire label again."""
import re
from collections import Counter

from PIL import Image, ImageOps

from .label_decision import tracking

# A short valid tracking code normally has at least 25 black runs. Allow
# a few merged bars here; only the decoder can validate the complete symbol.
_MIN_RUNS = 22
_MIN_GAP = 12
_BUDGET = 6
_DARK = [int(p < 145) for p in range(256)]
_RUN = re.compile(rb"\x01+")


def _between_cells(runs, i):
    """A pair of thin borders, each flanked by a clear margin and a guard."""
    before, left, right, after = runs[i-2:i+2]
    left_border = left[1] - left[0]
    right_border = right[1] - right[0]
    return (left[0] - before[1] >= 2 * left_border
            and after[0] - right[1] >= 2 * right_border
            and before[1] - before[0] >= 1.5 * left_border
            and after[1] - after[0] >= 1.5 * right_border)


def _wide_bounds(runs):
    """Find internal spaces in enlarged strips as well as inter-label gaps."""
    start = 0
    for i in range(1, len(runs)):
        gap = runs[i][0] - runs[i - 1][1]
        if gap < _MIN_GAP:
            continue
        # Three ordinary Code 128 characters span nine bars in 33 modules.
        # The local pitch estimate allows one pixel of rounding at a gap.
        # Measure on either side, excluding this gap so it cannot justify itself.
        # A normal space in Code 128 occupies at most four modules.
        pitch = []
        if i - start >= 10:
            pitch.append(runs[i - 1][0] - runs[i - 10][0])
        if i + 9 < len(runs):
            pitch.append(runs[i + 9][0] - runs[i][0])
        if pitch and (gap - 1) * 33 <= min(pitch) * 4:
            continue
        yield start, i
        start = i
    yield start, len(runs)


def _cells(runs):
    # Do not estimate the module width across a border between two labels.
    start = 0
    for i in range(_MIN_RUNS, len(runs) - _MIN_RUNS + 1):
        if (i - start >= _MIN_RUNS and runs[i][0] - runs[i - 1][1] >= _MIN_GAP
                and _between_cells(runs, i)):
            yield runs[start:i]
            start = i
    if start:
        yield runs[start:]
    # Keep the continuous interpretation if the apparent borders were data.
    yield runs


def _spans(row):
    runs = [m.span() for m in _RUN.finditer(row)]
    if len(runs) < _MIN_RUNS:
        return
    seen = set()
    for cell in _cells(runs):
        for bounds in _groups(cell):
            if bounds not in seen:
                seen.add(bounds)
                yield bounds


def _groups(runs):
    for start, end in _wide_bounds(runs):
        if not _MIN_RUNS <= end - start <= 124 or runs[end - 1][1] - runs[start][0] < 94:
            continue
        group = runs[start:end]
        # A hairline table rule may be closer than the normal quiet zone.
        # Start/stop bars in Code 128 are both two modules wide.
        unit = (group[-1][1] - group[0][0]) * .27 / len(group)
        a, b = group[0][1] - group[0][0], group[-1][1] - group[-1][0]
        gap_a, gap_b = group[1][0] - group[0][1], group[-1][0] - group[-2][1]
        # Matching one-pixel rules enclosing both ends occur on thumbnails.
        # Even when their gaps are short they are thinner than both guard bars.
        frame = a == b == 1 and min(gap_a, gap_b) >= 2 and unit >= .95
        first = int(frame or (a < 1.22 * unit and gap_a > 1.55 * unit))
        last = int(frame or (b < 1.22 * unit and gap_b > 1.55 * unit))
        yield group[first][0], group[-1 - last][1]


def _bands(im, vertical):
    # Subsample only *along* the stripes. Every pixel across a stripe matters.
    w, h = im.size[::-1] if vertical else im.size
    count = min(200, max(3, h // 4))
    if vertical:
        sample = im.resize((count, w), Image.Resampling.NEAREST).transpose(Image.Transpose.TRANSPOSE)
    else:
        sample = im.resize((w, count), Image.Resampling.NEAREST)
    buf = sample.point(_DARK).tobytes()
    rows = [int.from_bytes(buf[p:p+w], "little") for p in range(0, len(buf), w)]
    regions = []
    for i in range(1, count - 1):
        a, b, c = rows[i-1:i+2]
        stable = a & b & c
        if (stable ^ (stable << 8)).bit_count() < _MIN_RUNS * 2:
            continue
        for l, r in _spans(stable.to_bytes(w, "little")):
            mask = ((1 << (8 * (r - l))) - 1) << (8 * l)
            if (((a | b | c) ^ stable) & mask).bit_count() > (r - l) * .18:
                continue
            for region in reversed(regions):
                x0, x1, _, prev = region
                if prev >= i - 2 and abs(l - x0) <= 7 and abs(r - x1) <= 7:
                    region[3] = i
                    break
            else:
                regions.append([l, r, i, i])
    for l, r, start, end in regions:
        y = int((start + end + 1) * .5 * h / count)
        yield end - start + 3, vertical, l, r, y


def _decode(strip, decoder):
    # Supply a quiet zone without synthesizing any data modules. A single
    # interpolated read is insufficient to introduce a tracking number.
    padded = ImageOps.expand(strip, (32, 0), 255)
    votes = Counter()
    for scale, mode, level in ((2, Image.Resampling.BILINEAR, 105),
                               (3, Image.Resampling.LANCZOS, 105),
                               (4, Image.Resampling.LANCZOS, 135),
                               (5, Image.Resampling.BICUBIC, 128),
                               (6, Image.Resampling.BICUBIC, 128)):
        if scale > 4 and (strip.width > 480 or (votes and min(votes.values()) >= 2)):
            break
        expanded = padded.resize((scale * padded.width, 24), mode)
        bw = expanded.point([255 if p >= level else 0 for p in range(256)])
        result = decoder.read_barcodes(bw, formats=decoder.BarcodeFormat.Code128,
                                      try_downscale=False, try_rotate=False, try_invert=False)
        votes.update({n for z in result if z.valid and (n := tracking(z.text, z.format))})
    return [n for n, count in votes.items() if count >= 2]


def recover(image, decoder, known=()):
    """Return only validated symbols; cap the memory and number of retries."""
    if min(image.size) < 14 or max(image.size) < 94 or max(image.size) > 3000:
        return []
    im = image if image.mode == "L" else image.convert("L")
    regions = sorted((*_bands(im, False), *_bands(im, True)), reverse=True)
    found = []
    attempts = 0
    for _, vertical, l, r, y in regions:
        x0, y0, x1, y1 = (y - 2, l, y + 3, r) if vertical else (l, y - 2, r, y + 3)
        if any(a <= x0 + 6 and b <= y0 + 6 and c >= x1 - 6 and d >= y1 - 6 for a, b, c, d in known):
            continue
        strip = im.crop((x0, y0, x1, y1))
        if vertical:
            strip = strip.transpose(Image.Transpose.TRANSPOSE)
        found.extend(_decode(strip, decoder))
        attempts += 1
        if attempts >= _BUDGET:
            break
    return list(dict.fromkeys(found))
