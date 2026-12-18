"""On-screen text recognition (OCR) for VM screenshots.

Agents use this to "read the screen" and to "click the button labelled Save". Text is recognised by
Apple's Vision framework, driven through ``osascript -l JavaScript`` (JXA) and its Objective-C bridge:
no Python dependency, no compiled helper, and no Screen Recording permission, because it only reads the
image bytes it is handed. It runs on macOS hosts only; everywhere else, and whenever osascript or Vision
fail, :class:`OcrUnavailableError` is raised.

Coordinates
    Every box is in pixels of the image that was passed in, origin TOP-LEFT, ``y`` growing downwards: the
    same space as the screenshots agents receive. Vision reports rectangles normalised to 0..1 with the
    origin at the BOTTOM-LEFT, so the conversion is ``x = bx * W``, ``y = (1 - by - bh) * H`` (rounded
    outwards so a box always contains its text, see :func:`normalized_rect_to_pixels`). ``W`` and ``H`` are
    read from the decoded image inside the script, never taken from the caller. EXIF orientation is ignored:
    boxes are in the stored pixel grid.

Untrusted input
    The image bytes go to a private (0700) temporary directory and only the *path* reaches osascript, as
    an argv element, together with the options as one JSON argument. Nothing the caller supplies is ever
    spliced into the script source, which is a constant. The directory is removed afterwards, also on
    timeout and cancellation. Absurd inputs (over 128 MiB, over 100 megapixels, under 3 px a side) are
    refused before they can hurt.

Cost
    Every call starts one osascript process: about 0.3 s for ``accurate=True`` and 0.15 s for ``False``
    on Apple Silicon once Vision is warm. The first accurate recognition after an OS install or update can
    take up to a minute while macOS prepares the model; pass a generous ``timeout`` (or warm up once) if
    that matters. Nothing is cached between calls.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import difflib
import json
import logging
import math
import os
import re
import shutil
import signal
import sys
import tempfile
import time
import unicodedata
from typing import Any, Sequence

logger = logging.getLogger("parallels_mcp.ocr")

__all__ = [
    "OcrTimeoutError",
    "OcrUnavailableError",
    "TextBox",
    "find_in_boxes",
    "locate_text",
    "normalize_text",
    "normalized_rect_to_pixels",
    "recognize_text",
]

DEFAULT_TIMEOUT = 30.0
# A cold Vision model can take longer than the default. Below this, a timeout is
# the caller's limit and is not retried.
_WARMUP_TIMEOUT = 10.0
_WARMUPS: set[asyncio.Task[None]] = set()
MAX_IMAGE_BYTES = 128 * 1024 * 1024
MAX_PIXELS = 100_000_000
MAX_QUERY_CHARS = 1000
MAX_LANGUAGES = 8
MAX_LINES = 10_000
MAX_MATCHES = 200
FUZZY_RATIO = 0.8
# Images whose shorter side is below this many pixels are recognised on a 2x enlargement: Vision garbles or
# drops text under about 10 px tall, and a 640x480 VM screen is full of it. Coordinates are unaffected
# (Vision's are normalised). 0 turns the enlargement off.
UPSCALE_BELOW = 600

_OSASCRIPT = "/usr/bin/osascript"
_LANGUAGE_TAG = re.compile(r"^[A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8}){0,3}$")
_MAX_DETAIL_CHARS = 400
_EPSILON = 1e-6


class OcrUnavailableError(RuntimeError):
    """osascript or the Vision framework is missing or failing on this host."""


class OcrTimeoutError(OcrUnavailableError, TimeoutError):
    """Recognition did not finish in time and the osascript process was killed."""


@dataclass(frozen=True, slots=True)
class TextBox:
    """A piece of recognised text and where it is, in pixels of the recognised image (origin top-left)."""

    text: str
    confidence: float  # 0..1
    x: int
    y: int
    width: int
    height: int

    @property
    def center(self) -> tuple[int, int]:
        return self.x + self.width // 2, self.y + self.height // 2

    def to_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "confidence": self.confidence,
            "box": [self.x, self.y, self.width, self.height],
            "center": list(self.center),
        }


# -- normalisation ----------------------------------------------------------------------------------
#
# Matching ignores typography (curly quotes, dashes, ellipses, odd spaces, case) and the Cyrillic letters
# that are indistinguishable from Latin ones. That last part is there because Vision's automatic language
# detection now and then reads a Latin word with Cyrillic letters (it returned "Type" with a Cyrillic T, y,
# p and e, at confidence 1.0), which would otherwise make that label impossible to find. The script receives
# this same table as data, so both sides fold identically. It is for matching only: recognised text itself
# is never rewritten. Everything here is written as hex code points on purpose; look-alike characters must
# not appear literally in the source.


def _fold_table(replacement: str, *code_points: int) -> dict[str, str]:
    return {chr(code_point): replacement for code_point in code_points}


_PUNCTUATION: dict[str, str] = {
    # single quotes, grave accent, acute accent, prime, modifier apostrophe
    **_fold_table("'", 0x2018, 0x2019, 0x201A, 0x201B, 0x2032, 0x02BC, 0x0060, 0x00B4),
    # double quotes
    **_fold_table('"', 0x201C, 0x201D, 0x201E, 0x201F, 0x2033),
    # hyphens, figure dash, en and em dash, horizontal bar, minus sign
    **_fold_table("-", 0x2010, 0x2011, 0x2012, 0x2013, 0x2014, 0x2015, 0x2212),
}
# Cyrillic letters drawn the same as a Latin one: (Latin letter, Cyrillic code points).
_CYRILLIC_LOOKALIKES: dict[str, str] = {}
for _latin, _code_points in (
    ("A", (0x0410,)), ("B", (0x0412,)), ("E", (0x0415,)), ("K", (0x041A,)), ("M", (0x041C,)),
    ("H", (0x041D,)), ("O", (0x041E,)), ("P", (0x0420,)), ("C", (0x0421,)), ("T", (0x0422,)),
    ("Y", (0x0423,)), ("X", (0x0425,)), ("I", (0x0406, 0x04C0)), ("J", (0x0408,)), ("S", (0x0405,)),
    ("Q", (0x051A,)), ("W", (0x051C,)),
    ("a", (0x0430,)), ("e", (0x0435,)), ("o", (0x043E,)), ("p", (0x0440,)), ("c", (0x0441,)),
    ("y", (0x0443,)), ("x", (0x0445,)), ("i", (0x0456,)), ("j", (0x0458,)), ("s", (0x0455,)),
    ("h", (0x04BB,)), ("q", (0x051B,)), ("w", (0x051D,)), ("l", (0x04CF,)),
):
    _CYRILLIC_LOOKALIKES.update(_fold_table(_latin, *_code_points))
_FOLD: dict[str, str] = {**_PUNCTUATION, **_CYRILLIC_LOOKALIKES}
# Case folds that JavaScript's toLowerCase does not do and Python's casefold does: sharp s, capital sharp s,
# final sigma.
_CASEFOLD_EXTRA: dict[str, str] = {chr(0x00DF): "ss", chr(0x1E9E): "ss", chr(0x03C2): chr(0x03C3)}
_FOLD_TABLE = str.maketrans(_FOLD)


def normalize_text(text: str, *, case_sensitive: bool = False) -> str:
    """Canonical form used for matching.

    Unicode NFKC (so an ellipsis character becomes three periods and full-width or ligature forms become
    plain letters), curly quotes and typographic dashes to ASCII, Cyrillic look-alikes of Latin letters to
    Latin, invisible format characters dropped, whitespace collapsed and stripped, and case-folded unless
    ``case_sensitive``. The result is for comparison only; it is not meant to be shown.
    """

    text = unicodedata.normalize("NFKC", text.translate(_FOLD_TABLE)).translate(_FOLD_TABLE)
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    text = " ".join(text.split())
    return text if case_sensitive else text.casefold()


def _prepare_query(query: str, case_sensitive: bool) -> str:
    if not isinstance(query, str):
        raise TypeError("query must be a string")
    if len(query) > MAX_QUERY_CHARS:
        raise ValueError(f"query is too long ({len(query)} characters; the limit is {MAX_QUERY_CHARS})")
    needle = normalize_text(query, case_sensitive=case_sensitive)
    if not needle:
        raise ValueError("query must contain at least one visible character")
    return needle


# -- geometry ---------------------------------------------------------------------------------------


def normalized_rect_to_pixels(rect: Sequence[float], width: int, height: int) -> tuple[int, int, int, int]:
    """Vision rectangle to ``(x, y, w, h)`` pixels.

    ``rect`` is ``(bx, by, bw, bh)`` normalised to 0..1 with the origin at the bottom-left, as Vision
    reports it; the result has the origin at the top-left. Edges are rounded outwards, clamped to the
    image, and the box is at least one pixel in each direction.
    """

    if width <= 0 or height <= 0:
        raise ValueError("image dimensions must be positive")
    bx, by, bw, bh = (float(v) for v in rect)
    left = bx * width
    right = (bx + bw) * width
    top = (1.0 - by - bh) * height
    bottom = (1.0 - by) * height
    x0 = min(max(math.floor(left + _EPSILON), 0), width - 1)
    y0 = min(max(math.floor(top + _EPSILON), 0), height - 1)
    x1 = min(max(math.ceil(right - _EPSILON), x0 + 1), width)
    y1 = min(max(math.ceil(bottom - _EPSILON), y0 + 1), height)
    return x0, y0, x1 - x0, y1 - y0


def _reading_order(boxes: Sequence[TextBox]) -> list[int]:
    """Indices of ``boxes`` in reading order: rows top to bottom, each row left to right.

    Boxes share a row when they overlap vertically by at least half of the smaller height, measured against
    the first box of the row, so a few pixels of jitter between neighbours on one line do not reorder them.
    """

    count = len(boxes)
    if count < 2:
        return list(range(count))
    by_centre = sorted(range(count), key=lambda i: (boxes[i].y + boxes[i].height / 2.0, boxes[i].x, i))
    rows: list[list[int]] = []
    band_top = band_bottom = 0.0
    for index in by_centre:
        top = float(boxes[index].y)
        bottom = float(boxes[index].y + boxes[index].height)
        if rows:
            overlap = min(bottom, band_bottom) - max(top, band_top)
            if overlap >= 0.5 * max(1.0, min(bottom - top, band_bottom - band_top)):
                rows[-1].append(index)
                continue
        rows.append([index])
        band_top, band_bottom = top, bottom
    ordered: list[int] = []
    for row in rows:
        row.sort(key=lambda i: (boxes[i].x, boxes[i].y, i))
        ordered.extend(row)
    return ordered


# -- matching ---------------------------------------------------------------------------------------


def _is_word_char(ch: str) -> bool:
    """Letters, digits and underscore count as word characters; ideographs and kana, which are written
    without spaces, never do, so a hit inside a Chinese or Japanese run is not demoted as 'mid-word'."""

    if not ch:
        return False
    if ch == "_":
        return True
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return False
    return ch.isalnum()


def _is_whole_word(before: str, after: str, needle: str) -> bool:
    return not (_is_word_char(before) and _is_word_char(needle[0])) and not (
        _is_word_char(after) and _is_word_char(needle[-1])
    )


def _has_whole_word_hit(haystack: str, needle: str) -> bool:
    start = haystack.find(needle)
    while start != -1:
        end = start + len(needle)
        before = haystack[start - 1] if start > 0 else ""
        after = haystack[end] if end < len(haystack) else ""
        if _is_whole_word(before, after, needle):
            return True
        start = haystack.find(needle, start + 1)
    return False


def _similarity(needle: str, haystack: str) -> float:
    matcher = difflib.SequenceMatcher(None, needle, haystack, autojunk=False)
    if matcher.real_quick_ratio() < FUZZY_RATIO or matcher.quick_ratio() < FUZZY_RATIO:
        return 0.0
    return matcher.ratio()


def find_in_boxes(
    boxes: Sequence[TextBox], query: str, *, exact: bool = False, case_sensitive: bool = False
) -> list[TextBox]:
    """Rank already-recognised line boxes against ``query``; the boxes returned are the whole lines.

    Both sides go through :func:`normalize_text`. Ranking, best first: a line equal to the query, then lines
    containing it (whole-word hits before hits inside a longer word, so "Next" prefers "Next >" over
    "Nextcloud"), each in reading order. Only when nothing matches either way does it fall back to fuzzy
    matching (difflib ratio of at least 0.8, most similar first; with ``case_sensitive`` a line that differs
    from the query by case alone is not a fuzzy match). ``exact`` keeps only equal lines.

    Raises ``ValueError`` for a query with no visible characters.
    """

    needle = _prepare_query(query, case_sensitive)
    position = {index: rank for rank, index in enumerate(_reading_order(boxes))}
    haystacks = [normalize_text(box.text, case_sensitive=case_sensitive) for box in boxes]

    ranked: list[tuple[tuple[float, float, int], TextBox]] = []
    for index, haystack in enumerate(haystacks):
        if haystack == needle:
            ranked.append(((0, 0, position[index]), boxes[index]))
        elif not exact and needle in haystack:
            whole = 0 if _has_whole_word_hit(haystack, needle) else 1
            ranked.append(((1, whole, position[index]), boxes[index]))
    if not ranked and not exact:
        folded_needle = needle.casefold()
        for index, haystack in enumerate(haystacks):
            if case_sensitive and haystack.casefold() == folded_needle:
                continue  # differs by case only, which a case-sensitive caller wants told apart
            ratio = _similarity(needle, haystack)
            if ratio >= FUZZY_RATIO:
                ranked.append(((2, -ratio, position[index]), boxes[index]))
    ranked.sort(key=lambda item: item[0])
    return [box for _, box in ranked]


# -- the Vision script ------------------------------------------------------------------------------
#
# A constant: it never contains caller data. It gets an image path (argv[0]) and a JSON options document
# (argv[1]) and prints one ASCII-only JSON document, whatever happens.
#
# JXA traps this script works around (all verified on macOS 26/27):
#   * size_t / NSUInteger results come back as *strings*; everything numeric goes through Number().
#   * Reading an NSError through a Ref() (err[0]) after a failed call segfaults osascript. Passing $()
#     as the out-parameter is safe: it turns into the NSError, or stays [id nil].
#   * CF types (CGImageSource, CGImage) cannot be nil-tested; validity is judged by size and count.
#   * Vision silently ignores unsupported recognitionLanguages, so they are validated here.
_JXA_SCRIPT = r"""
ObjC.import('Foundation');
ObjC.import('CoreGraphics');
ObjC.import('ImageIO');
ObjC.import('Vision');

var OWN = Object.prototype.hasOwnProperty;

function isNil(o) {
  return o === null || o === undefined || String(o) === '[id nil]';
}

function emit(doc) {
  // ASCII-only output, whatever the locale of the parent process: everything else becomes a \\u escape.
  var json = JSON.stringify(doc), out = '';
  for (var i = 0; i < json.length; i++) {
    var code = json.charCodeAt(i);
    out += code < 127 ? json.charAt(i) : '\\u' + ('0000' + code.toString(16)).slice(-4);
  }
  return out;
}

function failure(kind, message, code) {
  var doc = {error: String(message), kind: kind};
  if (code !== undefined) doc.code = code;
  return emit(doc);
}

function fold(ch, table) {
  return OWN.call(table, ch) ? table[ch] : ch;
}

// Normalised copy of s plus, for every UTF-16 unit of it, the range of s it came from, so a match in the
// normalised text can be turned back into an NSRange of the recognised string.
function normalize(s, cfg) {
  var t = '', from = [], to = [];
  var wsFrom = -1, wsTo = -1;
  var unitRe = /[\s\S]\p{M}*/gu;
  var m;
  while ((m = unitRe.exec(s)) !== null) {
    var start = m.index, end = start + m[0].length;
    var raw = Array.from(m[0]).map(function (c) { return fold(c, cfg.fold); }).join('');
    var chars = Array.from(raw.normalize('NFKC'));
    for (var k = 0; k < chars.length; k++) {
      var ch = fold(chars[k], cfg.fold);
      if (/^\p{Cf}$/u.test(ch)) continue;
      if (/^\s$/u.test(ch)) {
        if (t.length > 0) {
          if (wsFrom < 0) wsFrom = start;
          wsTo = end;
        }
        continue;
      }
      if (wsFrom >= 0) {
        t += ' ';
        from.push(wsFrom);
        to.push(wsTo);
        wsFrom = -1;
      }
      if (!cfg.cs) ch = fold(ch.toLowerCase(), cfg.casefold);
      for (var j = 0; j < ch.length; j++) {
        from.push(start);
        to.push(end);
      }
      t += ch;
    }
  }
  return {t: t, from: from, to: to};
}

function lastChar(str) {
  var a = Array.from(str);
  return a.length ? a[a.length - 1] : '';
}

function firstChar(str) {
  var a = Array.from(str);
  return a.length ? a[0] : '';
}

function rectOf(box) {
  return [Number(box.origin.x), Number(box.origin.y), Number(box.size.width), Number(box.size.height)];
}

// Enlarged copy of a CGImage for recognising small text, or the original if CoreGraphics cannot make one.
function enlarge(cg, W, H, factor) {
  var w2 = Math.round(W * factor), h2 = Math.round(H * factor);
  var space = $.CGColorSpaceCreateDeviceRGB();
  // 8 bits per component RGBA; 1 is kCGImageAlphaPremultipliedLast (the named constant bridges as a string).
  var ctx = $.CGBitmapContextCreate(null, w2, h2, 8, 0, space, 1);
  $.CGContextSetInterpolationQuality(ctx, 3);  // kCGInterpolationHigh
  $.CGContextDrawImage(ctx, $.CGRectMake(0, 0, w2, h2), cg);
  var big = $.CGBitmapContextCreateImage(ctx);
  return Number($.CGImageGetWidth(big)) === w2 && Number($.CGImageGetHeight(big)) === h2 ? big : cg;
}

function resolveLanguages(req, wanted) {
  var supported = null;
  try {
    var e = $();
    var list = req.supportedRecognitionLanguagesAndReturnError(e);
    if (!isNil(list)) supported = ObjC.deepUnwrap(list);
  } catch (ex) {
    supported = null;
  }
  if (!supported || !supported.length) return {languages: wanted, bad: [], supported: []};
  var out = [], bad = [];
  wanted.forEach(function (want) {
    var w = String(want).toLowerCase().replace(/_/g, '-');
    var hit = supported.filter(function (s) { return s.toLowerCase() === w; });
    if (!hit.length) {
      var base = w.split('-')[0];
      hit = supported.filter(function (s) { return s.toLowerCase().split('-')[0] === base; });
    }
    if (!hit.length) bad.push(want);
    hit.forEach(function (s) { if (out.indexOf(s) < 0) out.push(s); });
  });
  return {languages: out, bad: bad, supported: supported};
}

function main(argv) {
  var path = String(argv[0]);
  var p = JSON.parse(String(argv[1]));
  var cfg = {fold: p.fold || {}, casefold: p.casefold || {}, cs: !!p.caseSensitive};
  var limits = p.limits;
  var locating = p.mode === 'locate';

  var Q = '';
  if (locating) {
    Q = normalize(String(p.query), cfg).t;
    if (!Q.length) return failure('argument', 'the query has no visible characters');
  }

  var src = $.CGImageSourceCreateWithURL($.NSURL.fileURLWithPath(path), $());
  if (Number($.CGImageSourceGetCount(src)) < 1) {
    return failure('image', 'the data is not an image this Mac can decode');
  }
  var cg = $.CGImageSourceCreateImageAtIndex(src, 0, $());
  var W = Number($.CGImageGetWidth(cg)), H = Number($.CGImageGetHeight(cg));
  if (!(W > 0 && H > 0)) return failure('image', 'the image could not be decoded');
  if (W < 3 || H < 3) {
    return failure('image', 'the image is too small for text recognition (' + W + 'x' + H +
                   ' pixels; both sides need at least 3)');
  }
  if (W * H > limits.pixels) {
    return failure('image', 'the image is too large (' + W + 'x' + H + ' pixels)');
  }

  var input = cg;
  if (p.upscaleBelow && Math.min(W, H) < p.upscaleBelow) {
    try { input = enlarge(cg, W, H, 2); } catch (ex) { input = cg; }
  }

  var req = $.VNRecognizeTextRequest.alloc.init;
  req.recognitionLevel = p.accurate ? 0 : 1;
  req.usesLanguageCorrection = !!p.accurate;
  if (p.languages && p.languages.length) {
    var res = resolveLanguages(req, p.languages);
    if (res.bad.length) {
      return failure('language', 'unsupported recognition language ' + res.bad.join(', ') +
                     (res.supported.length ? ' (' + (p.accurate ? 'accurate' : 'fast') +
                      ' mode supports: ' + res.supported.join(', ') + ')' : ''));
    }
    req.recognitionLanguages = $(res.languages);
  } else if (req.respondsToSelector('setAutomaticallyDetectsLanguage:')) {
    req.automaticallyDetectsLanguage = true;
  }

  var handler = $.VNImageRequestHandler.alloc.initWithCGImageOptions(input, $({}));
  var err = $();
  var ok = handler.performRequestsError($.NSArray.arrayWithObject(req), err);
  if (!ok) {
    var detail = 'the Vision request failed', code;
    try {
      if (!isNil(err)) {
        detail = ObjC.unwrap(err.localizedDescription);
        code = Number(err.code);
      }
    } catch (ex) {}
    return failure('vision', detail, code);
  }

  var results = req.results;
  var count = isNil(results) ? 0 : Number(results.count);
  var lines = [], matches = [], truncated = false;
  for (var i = 0; i < count; i++) {
    if (lines.length >= limits.lines) { truncated = true; break; }
    try {
      var obs = results.objectAtIndex(i);
      var cands = obs.topCandidates(locating ? 3 : 1);
      var nc = Number(cands.count);
      if (nc < 1) continue;
      var lineRect = rectOf(obs.boundingBox);
      var top = cands.objectAtIndex(0);
      var lineIndex = lines.length;
      lines.push({t: ObjC.unwrap(top.string), c: Number(top.confidence), r: lineRect});
      if (!locating) continue;

      for (var k = 0; k < nc; k++) {
        var cand = k === 0 ? top : cands.objectAtIndex(k);
        var text = k === 0 ? lines[lineIndex].t : ObjC.unwrap(cand.string);
        var N = normalize(text, cfg);
        var conf = Number(cand.confidence);
        var kept = 0, from = 0, at;
        while (matches.length < limits.matches && (at = N.t.indexOf(Q, from)) >= 0) {
          var last = at + Q.length - 1;
          from = last + 1;
          var before = lastChar(N.t.slice(Math.max(0, at - 2), at));
          var after = firstChar(N.t.slice(last + 1, last + 3));
          var whole = before === '' && after === '';
          if (p.exact && !whole) continue;
          var loc = N.from[at], len = N.to[last] - loc;
          var rect = lineRect;
          if (!whole) {
            var e2 = $();
            var box = cand.boundingBoxForRangeError($.NSMakeRange(loc, len), e2);
            if (!isNil(box)) rect = rectOf(box.boundingBox);
          }
          matches.push({i: lineIndex, k: k, t: text.substr(loc, len), c: conf, r: rect, b: before, a: after});
          kept++;
        }
        if (kept > 0) break;
      }
    } catch (ex) {
      continue;
    }
  }
  return emit({w: W, h: H, lines: lines, matches: matches, truncated: truncated});
}

function run(argv) {
  try {
    return main(argv);
  } catch (ex) {
    return failure('internal', ex && ex.message ? ex.message : ex);
  }
}
"""


# -- running it -------------------------------------------------------------------------------------


def _osascript_path() -> str | None:
    if sys.platform != "darwin":
        return None
    if os.access(_OSASCRIPT, os.X_OK):
        return _OSASCRIPT
    return shutil.which("osascript")


def _parse_document(text: str) -> Any:
    """The script prints one JSON line; accept it even if something else wrote a stray line before it."""

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        lines = [line for line in text.splitlines() if line.strip()]
        if not lines:
            raise
        return json.loads(lines[-1])


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= _MAX_DETAIL_CHARS else text[:_MAX_DETAIL_CHARS] + "..."


def _check_inputs(image: bytes, languages: list[str] | None, timeout: float) -> tuple[bytes, list[str] | None]:
    if not isinstance(image, (bytes, bytearray, memoryview)):
        raise TypeError("image must be bytes")
    data = bytes(image)
    if not data:
        raise ValueError("image is empty")
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(f"image is too large ({len(data)} bytes; the limit is {MAX_IMAGE_BYTES})")
    if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not timeout > 0:
        raise ValueError("timeout must be greater than zero")
    tags: list[str] | None = None
    if languages is not None:
        if isinstance(languages, str):
            raise TypeError("languages must be a list of language tags, not a string")
        tags = []
        for tag in languages:
            if not isinstance(tag, str) or not _LANGUAGE_TAG.match(tag):
                raise ValueError(f"invalid language tag {tag!r}; expected something like 'en-US' or 'fr'")
            tags.append(tag.replace("_", "-"))
        if len(tags) > MAX_LANGUAGES:
            raise ValueError(f"at most {MAX_LANGUAGES} languages may be given")
        tags = tags or None
    return data, tags


async def _run_script(image: bytes, options: dict[str, Any], timeout: float) -> dict[str, Any]:
    """Run the Vision script on ``image`` and return its decoded JSON document."""

    osascript = _osascript_path()
    if osascript is None:
        raise OcrUnavailableError(
            "On-screen text recognition needs macOS: osascript (JavaScript for Automation) is not available here"
        )
    options = {
        **options,
        "fold": _FOLD,
        "casefold": _CASEFOLD_EXTRA,
        "upscaleBelow": UPSCALE_BELOW,
        "limits": {"pixels": MAX_PIXELS, "lines": MAX_LINES, "matches": MAX_MATCHES},
    }
    started = time.monotonic()
    workdir = tempfile.mkdtemp(prefix="parallels-mcp-ocr-")  # 0700, unguessable
    process: asyncio.subprocess.Process | None = None
    keep = False
    try:
        image_path = os.path.join(workdir, "image")
        descriptor = os.open(image_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(image)
        argv = (
            osascript, "-l", "JavaScript", "-e", _JXA_SCRIPT,
            "--", image_path, json.dumps(options, ensure_ascii=True, separators=(",", ":")),
        )
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise OcrUnavailableError(f"Could not start osascript: {exc}") from exc
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            # The first accurate pass after a macOS update can outlast 30s while
            # Vision compiles its model. Leave that process running so the next
            # call is warm, and let the caller retry in fast mode.
            if timeout >= _WARMUP_TIMEOUT and process is not None and process.returncode is None:
                keep = True
                proc = process
                work = workdir
                process = None

                async def _finish() -> None:
                    try:
                        await proc.wait()
                    except Exception:
                        pass
                    shutil.rmtree(work, ignore_errors=True)

                task = asyncio.create_task(_finish())
                _WARMUPS.add(task)
                task.add_done_callback(_WARMUPS.discard)
            raise OcrTimeoutError(
                f"Text recognition timed out after {timeout:g}s. The first recognition after a "
                "macOS install or update can be slow while Vision prepares its model; retry, or allow more time."
            ) from exc
    finally:
        if not keep and process is not None and process.returncode is None:
            process.kill()
            try:
                await process.wait()
            except Exception:  # pragma: no cover - nothing useful to do if reaping fails
                pass
        if not keep:
            shutil.rmtree(workdir, ignore_errors=True)

    logger.debug("osascript OCR finished in %.3fs (returncode %s)", time.monotonic() - started, process.returncode)
    detail = _clip(stderr.decode("utf-8", errors="replace"))
    if process.returncode is not None and process.returncode < 0:
        try:
            name = signal.Signals(-process.returncode).name
        except ValueError:
            name = f"signal {-process.returncode}"
        raise OcrUnavailableError(f"osascript crashed ({name}) while recognising text" + (f": {detail}" if detail else ""))
    if process.returncode != 0:
        raise OcrUnavailableError(f"osascript failed with exit code {process.returncode}: {detail or 'no error output'}")
    text = stdout.decode("utf-8", errors="replace")
    try:
        document = _parse_document(text)
    except ValueError as exc:
        raise OcrUnavailableError(f"osascript returned unreadable output: {_clip(text) or detail or 'nothing'}") from exc
    if not isinstance(document, dict):
        raise OcrUnavailableError("osascript returned an unexpected document")
    if "error" in document:
        message = _clip(str(document.get("error")))
        if document.get("kind") in ("image", "language", "argument") or document.get("code") == 13:
            raise ValueError(message)
        raise OcrUnavailableError(f"Vision text recognition failed: {message}")
    return document


def _make_box(text: Any, confidence: Any, rect: Any, width: int, height: int) -> TextBox | None:
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        x, y, w, h = normalized_rect_to_pixels(rect, width, height)
        score = float(confidence)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(score):
        score = 0.0
    return TextBox(text.strip(), round(min(max(score, 0.0), 1.0), 3), x, y, w, h)


def _image_size(document: dict[str, Any]) -> tuple[int, int]:
    try:
        width, height = int(document["w"]), int(document["h"])
    except (KeyError, TypeError, ValueError):
        raise OcrUnavailableError("osascript returned no image size") from None
    if width <= 0 or height <= 0:
        raise OcrUnavailableError("osascript returned an empty image size")
    return width, height


def _line_boxes(document: dict[str, Any], width: int, height: int) -> list[TextBox | None]:
    """One entry per recognised line, in the script's order; unusable entries stay as ``None`` so match
    records, which refer to lines by index, keep pointing at the right one."""

    lines = document.get("lines")
    if not isinstance(lines, list):
        return []
    boxes: list[TextBox | None] = []
    for entry in lines:
        if isinstance(entry, dict):
            boxes.append(_make_box(entry.get("t"), entry.get("c"), entry.get("r"), width, height))
        else:
            boxes.append(None)
    return boxes


# -- public API -------------------------------------------------------------------------------------


async def recognize_text(
    image: bytes,
    *,
    languages: list[str] | None = None,
    accurate: bool = True,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[TextBox]:
    """Line-level recognized text, in reading order (top-to-bottom, then left-to-right).

    ``languages`` are BCP-47 tags such as ``["en-US"]`` or ``["de", "fr"]``; a bare language is accepted
    where Vision supports a regional variant of it. Omitted, the language is detected automatically.
    Unsupported tags raise ``ValueError`` (Vision itself would silently ignore them). ``accurate=False``
    selects Vision's fast model: about twice as quick but noticeably worse on small UI text, limited to six
    Latin-script languages, and its confidence is always 0.5.

    Raises ``ValueError`` for a bad argument or an undecodable image, :class:`OcrUnavailableError` when
    osascript or Vision cannot run (:class:`OcrTimeoutError` on timeout).
    """

    data, tags = _check_inputs(image, languages, timeout)
    options = {"mode": "recognize", "accurate": bool(accurate), "languages": tags, "caseSensitive": False}
    try:
        document = await _run_script(data, options, timeout)
    except OcrTimeoutError:
        if not accurate or timeout < _WARMUP_TIMEOUT:
            raise
        document = await _run_script(data, {**options, "accurate": False}, timeout)
    width, height = _image_size(document)
    boxes = [box for box in _line_boxes(document, width, height) if box is not None]
    return [boxes[i] for i in _reading_order(boxes)]


async def locate_text(
    image: bytes,
    query: str,
    *,
    exact: bool = False,
    case_sensitive: bool = False,
    languages: list[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[TextBox]:
    """Boxes for occurrences of ``query``, best first.

    A box covers just the matched characters (Vision's per-range box), so "Save" inside "Save As..." gets a
    box around "Save" and its ``text`` is the matched characters. Matching is done on
    :func:`normalize_text`-ed text. Best first means: a line equal to the query, then whole-word hits, then
    hits inside a longer word, each in reading order (an occurrence found only in Vision's second or third
    transcription of a line ranks after the first-choice ones of its kind). If nothing contains the query
    it falls back to fuzzy matching (difflib ratio of at least 0.8), and those boxes cover the whole line.
    ``exact`` accepts only lines equal to the query. Uses the accurate model.

    Raises ``ValueError`` for an empty query, a bad argument or an undecodable image,
    :class:`OcrUnavailableError` when osascript or Vision cannot run (:class:`OcrTimeoutError` on timeout).
    """

    # Validate the query before any process is started; the script normalises it again with the same rules.
    needle = _prepare_query(query, case_sensitive)
    data, tags = _check_inputs(image, languages, timeout)
    options = {
        "mode": "locate",
        "accurate": True,
        "languages": tags,
        "query": query,
        "exact": bool(exact),
        "caseSensitive": bool(case_sensitive),
    }
    try:
        document = await _run_script(data, options, timeout)
    except OcrTimeoutError:
        if timeout < _WARMUP_TIMEOUT:
            raise
        document = await _run_script(data, {**options, "accurate": False}, timeout)
    width, height = _image_size(document)
    lines = _line_boxes(document, width, height)
    usable = [index for index, box in enumerate(lines) if box is not None]
    line_boxes = [box for box in lines if box is not None]
    position = {usable[at]: rank for rank, at in enumerate(_reading_order(line_boxes))}

    ranked: list[tuple[tuple[int, int, int, int], TextBox]] = []
    for match in document.get("matches") or []:
        if not isinstance(match, dict):
            continue
        line_index = match.get("i")
        if not isinstance(line_index, int) or line_index not in position:
            continue
        box = _make_box(match.get("t"), match.get("c"), match.get("r"), width, height)
        if box is None:
            continue
        before, after = match.get("b"), match.get("a")
        if not isinstance(before, str) or not isinstance(after, str):
            continue
        if not before and not after:
            tier = 0
        elif exact:
            continue
        else:
            tier = 1 if _is_whole_word(before, after, needle) else 2
        candidate = match.get("k")
        ranked.append(((tier, candidate if isinstance(candidate, int) else 0, position[line_index], box.x), box))
    if ranked:
        ranked.sort(key=lambda item: item[0])
        return [box for _, box in ranked]

    # No occurrence of the query: fuzzy fallback over the whole lines (also covers any difference between
    # the script's and Python's normalisation, which would show up here as a whole-line substring hit).
    return find_in_boxes(line_boxes, query, exact=exact, case_sensitive=case_sensitive)
