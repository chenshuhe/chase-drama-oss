"""从文件名/大小里粗略解析画质规格并打分，用于洗版比较。

分数只是相对排序（越高越好），不是绝对码率：
  2160p=900 1080p=600 720p=300 480p=100
  DV=+250 HDR=+180
  HEVC=+60 AVC=+20
  Atmos=+60 TrueHD=+50 DTS-HD=+40 DTS=+25 AC3=+10
  60fps=+20
"""
import re

_RES_RULES = [
    (r"2160[pi]|4k|uhd", 2160),
    (r"1080[pi]", 1080),
    (r"720[pi]", 720),
    (r"576[pi]", 576),
    (r"480[pi]", 480),
]
_RES_W = {2160: 900, 1080: 600, 720: 300, 576: 150, 480: 100}
_HDR_RULES = [(r"dolby\s*vision|dovi|杜比视界|dv(?!d|r)", "dv", 250), (r"hdr10\+|hdr10|hdr", "hdr", 180)]
_CODEC_RULES = [(r"hevc|h\.?265|x265", "hevc", 60), (r"avc|h\.?264|x264", "avc", 20)]
_AUDIO_RULES = [
    (r"atmos|全景声", "atmos", 60),
    (r"truehd", "truehd", 50),
    (r"dts[\s._-]?hd|dts[\s._-]?x", "dtshd", 40),
    (r"dts", "dts", 25),
    (r"e?ac3|ddp|eac3", "ac3", 10),
    (r"aac", "aac", 5),
]
_FPS_RULES = [(r"60\s*(?:fps|帧)", 20), (r"50\s*(?:fps|帧)", 10)]


def parse(text):
    """解析一个文件名/目录名，返回 spec dict（缺项为 None）。"""
    t = (text or "").lower()
    spec = {"res": None, "hdr": None, "codec": None, "audio": None, "fps": None}
    for pat, val in _RES_RULES:
        if re.search(pat, t):
            spec["res"] = val
            break
    for pat, name, _w in _HDR_RULES:
        if re.search(pat, t):
            spec["hdr"] = name
            break
    for pat, name, _w in _CODEC_RULES:
        if re.search(pat, t):
            spec["codec"] = name
            break
    for pat, name, _w in _AUDIO_RULES:
        if re.search(pat, t):
            spec["audio"] = name
            break
    for pat, _w in _FPS_RULES:
        if re.search(pat, t):
            spec["fps"] = 60 if "60" in pat else 50
            break
    return spec


def score(spec):
    if not spec:
        return 0
    s = _RES_W.get(spec.get("res") or 0, 0)
    hdr_w = {k: w for _p, k, w in _HDR_RULES}.get(spec.get("hdr"), 0)
    codec_w = {k: w for _p, k, w in _CODEC_RULES}.get(spec.get("codec"), 0)
    audio_w = {k: w for _p, k, w in _AUDIO_RULES}.get(spec.get("audio"), 0)
    fps_w = 20 if spec.get("fps") == 60 else 10 if spec.get("fps") == 50 else 0
    return int(s + hdr_w + codec_w + audio_w + fps_w)


def label(spec):
    """人类可读的规格串，例如 2160p DV HEVC Atmos 60fps。"""
    if not spec:
        return "未知"
    parts = []
    if spec.get("res"):
        parts.append(f"{spec['res']}p")
    if spec.get("hdr") == "dv":
        parts.append("DV")
    elif spec.get("hdr") == "hdr":
        parts.append("HDR")
    if spec.get("codec"):
        parts.append(spec["codec"].upper())
    if spec.get("audio"):
        parts.append(spec["audio"].capitalize())
    if spec.get("fps"):
        parts.append(f"{spec['fps']}fps")
    return " ".join(parts) or "未知"


def best_of(names):
    """一组文件名里挑最高分，返回 (score, spec, label)。"""
    best_s, best_spec = -1, None
    for n in names:
        sp = parse(n)
        sc = score(sp)
        if sc > best_s:
            best_s, best_spec = sc, sp
    if best_spec is None:
        return 0, None, "未知"
    return best_s, best_spec, label(best_spec)
