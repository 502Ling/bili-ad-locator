#!/usr/bin/env python3
"""ad_locate.py — 定位 B 站视频里的恰饭/广告片段。

子命令：
  cached  查本地索引 state/ad-segments.md（最快，0 网络 0 token）
  api     按 BVID 查 BilibiliSponsorBlock 众包库（上游已于 2026-12 停止服务，仅保留作探测）
  fetch   给 BV 号：调 view 接口拿 cid → 下弹幕并解压 → yt-dlp 下视频 → 写 meta.json
  scan    本地视频扫描：弹幕关键词聚类 + 画面切点密度 → 输出候选区间
  grid    生成带秒数标注的接触表（交给 vision 判定）
  report  打印标准结论并把一行记录追加到本地索引
  submit / vote / info  社区库写操作（同样已随上游下线）

典型流程：
  python ad_locate.py cached --bv BV1xxxxxxxxx
    → 命中：直接用，结束
    → 未命中：
  python ad_locate.py fetch --bv BV1xxxxxxxxx --outdir work
  python ad_locate.py scan  --video work/video.mp4 --danmaku work/danmaku.xml --outdir work
  python ad_locate.py grid  --frames work/f1 --start 60 --end 120 --step 5 --index-base 0 --out work/g.jpg
    → 把接触表交给视觉模型判定，再视需要 --step 2 收边界
  python ad_locate.py report --bv BV1xxxxxxxxx --start 59 --end 117 --product "xxx" --confidence 高 --note "切点+弹幕"
"""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request

API = "https://bsbsb.top/api/skipSegments"

# 观众提到广告时常用的词。注意用口语变体（"接广""广子"），单搜"广告/恰饭/推广"会漏。
AD_WORDS = [
    "接广", "广子", "广告", "恰饭", "恰钱", "恰", "金主", "赞助", "商单",
    "链接", "小黄车", "优惠券", "券后", "底价", "下单", "买了", "买一个",
    "谢谢金主", "催更", "跳过", "空降", "无广",
]
# 广告结束处的高频反应（用来确认结束边界）
BACK_WORDS = ["欢迎回来", "回来了", "终于回来了", "回来了回来了"]


def log(*a):
    print(*a, file=sys.stderr)


# ─────────────────────────── api ───────────────────────────
def cmd_api(args):
    url = f"{API}?videoID={args.bv}"
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (ad-locate/1.0)",
        "origin": "ad-locate",
        "x-ext-version": "1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        # 关键区分：API 自己返回的 404 是 JSON 且代表「该视频无片段」；
        # nginx/网关返回的 404 是 HTML，代表**服务端整体不可用**，绝不能当成「无条目」——
        # 2026-12-05 实测 bsbsb.top 接口全线下线，旧逻辑把它静默报成「库中无条目」，造成假阴性。
        if e.code == 404 and "<html" in body[:400].lower():
            print(json.dumps({"hit": False, "bv": args.bv, "api_down": True,
                              "error": "众包 API 不可用：/api/skipSegments 返回 HTML 404（服务端疑似已停）"},
                             ensure_ascii=False))
            return 1
        if e.code == 404:
            print(json.dumps({"hit": False, "bv": args.bv, "reason": "库中无条目"}, ensure_ascii=False))
            return 0
        print(json.dumps({"hit": False, "bv": args.bv, "error": f"HTTP {e.code}"}, ensure_ascii=False))
        return 1
    except Exception as e:
        print(json.dumps({"hit": False, "bv": args.bv, "error": str(e)}, ensure_ascii=False))
        return 1

    if not data:
        print(json.dumps({"hit": False, "bv": args.bv, "reason": "库中无条目（众包未覆盖，需本地扫描）"}, ensure_ascii=False))
        return 0
    segs = [s for s in data if s.get("category") in ("sponsor", "selfpromo", "intro", "outro", "interaction")]
    if not segs:
        cats = sorted({s.get("category") for s in data})
        print(json.dumps({"hit": False, "bv": args.bv,
                          "reason": f"有条目但无广告类片段（类别: {cats}）"}, ensure_ascii=False))
        return 0
    out = []
    for s in sorted(segs, key=lambda x: x["segment"][0]):
        st, en = s["segment"][0], s["segment"][1]
        out.append({
            "category": s.get("category"),
            "start": round(st, 1),
            "end": round(en, 1),
            "start_hms": fmt(st),
            "end_hms": fmt(en),
            "duration_s": round(en - st, 1),
            "ratio": f"{(en - st) / s['videoDuration'] * 100:.0f}%" if s.get("videoDuration") else None,
            "votes": s.get("votes", 0),
            "locked": s.get("locked", 0),
            "uuid": s.get("UUID"),
            "confidence": "locked" if s.get("locked") else ("low" if s.get("votes", 0) < 3 else "ok"),
        })
    print(json.dumps({"hit": True, "bv": args.bv, "source": "bsbsb.top(众包)", "segments": out}, ensure_ascii=False, indent=1))
    return 0


def fmt(t):
    t = int(round(t))
    return f"{t // 60}:{t % 60:02d}"


# ─────────────────────────── scan ───────────────────────────
def load_danmaku(path):
    raw = open(path, encoding="utf-8", errors="replace").read()
    items = re.findall(r'<d p="([^"]+)"[^>]*>(.*?)</d>', raw, re.S)
    out = []
    for p, txt in items:
        try:
            out.append((float(p.split(",")[0]), txt.strip()))
        except ValueError:
            continue
    out.sort()
    return out


def _extract_via_pipe(ffmpeg, video, fdir, fps):
    """ffmpeg 写不了文件时的绕法（常见 Permission denied）：
    让 ffmpeg 把 mjpeg 吐到 stdout，Python 按 FF D9 标记切帧自己写盘。"""
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", video,
           "-vf", f"fps={fps},scale=320:-1", "-q:v", "3",
           "-f", "image2pipe", "-vcodec", "mjpeg", "-"]
    p = subprocess.run(cmd, stdout=subprocess.PIPE)
    data = p.stdout or b""
    chunks, start = [], 0
    while True:
        j = data.find(b"\xff\xd9", start)
        if j < 0:
            break
        chunks.append(data[start:j + 2])
        start = j + 2
    for i, c in enumerate(chunks, 1):
        with open(os.path.join(fdir, f"f_{i:04d}.jpg"), "wb") as f:
            f.write(c)
    return len(chunks)


def ensure_frames(video, outdir, fps):
    fdir = os.path.join(outdir, "f1")
    os.makedirs(fdir, exist_ok=True)
    have = [f for f in os.listdir(fdir) if f.endswith(".jpg")]
    if have:
        log(f"[frames] 复用已有 {len(have)} 张：{fdir}")
        return fdir
    ffmpeg = os.environ.get("FFMPEG") or "ffmpeg"
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-i", video,
           "-vf", f"fps={fps},scale=320:-1", "-q:v", "3", os.path.join(fdir, "f_%04d.jpg")]
    log("[frames] 抽帧中…")
    n = 0
    try:
        subprocess.run(cmd, check=True)
        n = len([f for f in os.listdir(fdir) if f.endswith(".jpg")])
    except subprocess.CalledProcessError:
        n = len([f for f in os.listdir(fdir) if f.endswith(".jpg")])
    if n == 0:
        log("[frames] 直接写盘失败（常见：Permission denied），改走管道…")
        n = _extract_via_pipe(ffmpeg, video, fdir, fps)
    log(f"[frames] 完成 {n} 张")
    return fdir


def cut_density(fdir, fps):
    """相邻帧灰度均值差 → 每秒差分量，用于找快切密集区。"""
    from PIL import Image, ImageChops, ImageStat
    files = sorted(f for f in os.listdir(fdir) if f.endswith(".jpg"))
    prev, diffs = None, []
    for i, fn in enumerate(files):
        im = Image.open(os.path.join(fdir, fn)).convert("L").resize((160, 90))
        if prev is not None:
            diffs.append((i / fps, ImageStat.Stat(ImageChops.difference(im, prev)).mean[0]))
        prev = im
    return diffs


def cluster(times, gap=12.0):
    """把时间点聚成区间（相邻间隔 > gap 秒就断开）。"""
    if not times:
        return []
    times = sorted(times)
    out = [[times[0], times[0]]]
    for t in times[1:]:
        if t - out[-1][1] <= gap:
            out[-1][1] = t
        else:
            out.append([t, t])
    return out


def cmd_scan(args):
    os.makedirs(args.outdir, exist_ok=True)
    fdir = ensure_frames(args.video, args.outdir, args.fps)
    diffs = cut_density(fdir, args.fps)

    # 每 10 秒的切点强度（差分量超过 60 的帧数）
    buckets = {}
    for sec, d in diffs:
        b = int(sec // 10) * 10
        buckets.setdefault(b, [])
        buckets[b].append(d)
    heat = {b: sum(1 for d in v if d > 60) for b, v in buckets.items()}
    hot = sorted(heat.items(), key=lambda kv: -kv[1])[:6]

    dm = load_danmaku(args.danmaku) if args.danmaku else []
    ad_hits = [(t, x) for t, x in dm if any(w in x for w in AD_WORDS)]
    back_hits = [(t, x) for t, x in dm if any(w in x for w in BACK_WORDS)]

    print("=" * 60)
    print(f"画面切点密集区（每10秒内强切帧数 top6）: " + ", ".join(f"{b}-{b+10}s:{n}" for b, n in hot))
    if dm:
        print(f"\n弹幕总数 {len(dm)}；广告类关键词命中 {len(ad_hits)} 条")
        for a, b in cluster([t for t, _ in ad_hits]):
            print(f"  关键词聚类区间 {fmt(a)}-{fmt(b)} ({a:.0f}-{b:.0f}s)")
        for t, x in ad_hits[:12]:
            print(f"    {t:6.1f} {x[:40]}")
        if back_hits:
            print(f"\n「欢迎回来」类 {len(back_hits)} 条（广告结束边界的强证据）:")
            for t, x in back_hits[:8]:
                print(f"    {t:6.1f} {x[:40]}")

    # 候选区间：关键词聚类（≥2 条才算，单条噪声太多）∪ 切点最热的桶，合并重叠，按证据强度排序取前 3
    raw = []
    for a, b in cluster([t for t, _ in ad_hits]):
        n = sum(1 for t, _ in ad_hits if a - 1 <= t <= b + 1)
        if n >= 2:
            raw.append((max(0, a - 8), b + 6, n * 2))
    for b, n in hot[:3]:
        if n >= 3:
            raw.append((max(0, b - 10), b + 20, n))
    raw.sort()
    merged = []
    for a, b, sc in raw:
        if merged and a <= merged[-1][1] + 3:
            merged[-1][1] = max(merged[-1][1], b)
            merged[-1][2] = max(merged[-1][2], sc)
        else:
            merged.append([a, b, sc])
    cands = sorted([tuple(map(round, m[:2])) for m in sorted(merged, key=lambda m: -m[2])[:3]])

    print("\n候选区间（交给 vision 判定）:")
    if not cands:
        n = len([f for f in os.listdir(fdir) if f.endswith(".jpg")])
        step = max(10, round(n / 18))
        print("  （无强候选：可能是无广告视频，或广告是长镜头无切点）")
        print("  兜底：全片粗扫一遍（每 %ds 一格），确认没有漏" % step)
        print(f'  python ad_locate.py grid --frames "{fdir}" --start 0 --end {max(0, n - 1)} '
              f'--step {step} --out "{os.path.join(args.outdir, "grid_all.jpg")}"')
        print("=" * 60)
        return
    for a, b in cands:
        print(f"  {fmt(a)}-{fmt(b)}  ({a}-{b}s)")
    print("\n下一步（每个候选区间生成一张接触表，再问 vision）:")
    for a, b in cands:
        step = 5 if b - a > 40 else 2
        print(f'  python ad_locate.py grid --frames "{fdir}" --start {a} --end {b} --step {step} '
              f'--out "{os.path.join(args.outdir, f"grid_{a}-{b}.jpg")}"')
    print("=" * 60)


# ─────────────────────────── grid ───────────────────────────
def cmd_grid(args):
    from PIL import Image, ImageDraw
    files = sorted(f for f in os.listdir(args.frames) if f.endswith(".jpg"))
    if not files:
        sys.exit("frames 目录为空")
    want = list(range(args.start, args.end + 1, args.step))
    ims = []
    for s in want:
        idx = s if args.index_base == 1 else s + 1
        if idx < 1 or idx > len(files):
            continue
        im = Image.open(os.path.join(args.frames, files[idx - 1])).convert("RGB")
        im = im.resize((args.scale, int(im.height * args.scale / im.width)))
        dr = ImageDraw.Draw(im)
        dr.rectangle([0, 0, 46, 14], fill="black")
        dr.text((2, 1), f"{s}s", fill="white")
        ims.append(im)
    if not ims:
        sys.exit("没有可用帧，检查 --start/--end 与抽帧 fps")
    cols = args.cols
    h = ims[0].height
    rows = (len(ims) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * args.scale, rows * h), "black")
    for i, im in enumerate(ims):
        sheet.paste(im, ((i % cols) * args.scale, (i // cols) * h))
    sheet.save(args.out, quality=88)
    print(json.dumps({"grid": os.path.abspath(args.out), "cells": len(ims),
                      "seconds": want[:len(ims)], "size": sheet.size}, ensure_ascii=False))


# ─────────────────────────── fetch ───────────────────────────
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def _get(url, timeout=25):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Referer": "https://www.bilibili.com/",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _decompress_danmaku(raw):
    """弹幕接口返回压缩二进制；压缩方式变过，按 15 / -15 / 31 / 47 依次试。"""
    import zlib
    for w in (15, -15, 31, 47):
        try:
            out = zlib.decompress(raw, w)
            if b"<" in out[:200]:
                return out
        except Exception:
            continue
    return raw  # 可能本来就是明文 XML


def cmd_fetch(args):
    outdir = args.outdir
    os.makedirs(outdir, exist_ok=True)

    info = json.loads(_get(f"https://api.bilibili.com/x/web-interface/view?bvid={args.bv}"))
    if info.get("code") != 0:
        sys.exit(f"view API 失败: code={info.get('code')} {info.get('message')}")
    d = info["data"]
    pages = d.get("pages") or []
    meta = {
        "bv": args.bv,
        "title": d.get("title"),
        "uploader": (d.get("owner") or {}).get("name"),
        "duration": d.get("duration"),
        "cid": d.get("cid"),
        "pubdate": d.get("pubdate"),
        "pages": len(pages),
    }
    log(f"[fetch] {meta['title']} | {meta['uploader']} | {meta['duration']}s | cid={meta['cid']}")
    if len(pages) > 1:
        log(f"[fetch] 注意：这是 {len(pages)} P 的视频，默认只取 P1（--no-playlist）")

    # 弹幕
    if not args.no_danmaku:
        dm_path = os.path.join(outdir, "danmaku.xml")
        try:
            raw = _get(f"https://api.bilibili.com/x/v1/dm/list.so?oid={meta['cid']}")
            xml = _decompress_danmaku(raw)
            with open(dm_path, "wb") as f:
                f.write(xml)
            meta["danmaku"] = dm_path
            meta["danmaku_bytes"] = len(xml)
            log(f"[fetch] 弹幕 {len(xml)} bytes → {dm_path}")
        except Exception as e:
            log(f"[fetch] 弹幕获取失败: {e}")

    # 视频（只下视频轨：不加 +ba，避免走 ffmpeg 合并）
    if not args.no_video:
        have = [f for f in os.listdir(outdir)
                if f.startswith("video.") and f.endswith((".mp4", ".mkv", ".flv", ".webm"))]
        if have:
            meta["video"] = os.path.join(outdir, have[0])
            log(f"[fetch] 复用已有视频 {meta['video']}")
        else:
            ytdlp = args.ytdlp or os.environ.get("YTDLP") or "yt-dlp"
            cmd = [ytdlp, "--no-warnings", "--no-playlist",
                   "-f", "bv*[height<=720]/bv*",
                   "-o", os.path.join(outdir, "video.%(ext)s"),
                   f"https://www.bilibili.com/video/{args.bv}/"]
            log("[fetch] yt-dlp 下载中…")
            subprocess.run(cmd, check=True)
            got = [f for f in os.listdir(outdir)
                   if f.startswith("video.") and f.endswith((".mp4", ".mkv", ".flv", ".webm"))]
            if got:
                meta["video"] = os.path.join(outdir, got[0])

    with open(os.path.join(outdir, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    print(json.dumps(meta, ensure_ascii=False, indent=1))
    return 0


# ─────────────────────────── submit / vote ───────────────────────────
def _userid(args):
    if getattr(args, "userid", None):
        return args.userid
    env = os.environ.get("BSBSB_USERID")
    if env:
        return env
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".bsbsb_userid")
    if os.path.exists(p):
        return open(p, encoding="utf-8").read().strip()
    sys.exit("缺少私人 userID：用 --userid、环境变量 BSBSB_USERID，或先写 .bsbsb_userid 文件")


def _post(url, payload):
    import urllib.error
    body = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "User-Agent": "ad-locate/1.0",
        "origin": "ad-locate",
        "x-ext-version": "1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            return r.status, json.loads(r.read().decode() or "null")
    except urllib.error.HTTPError as e:
        txt = e.read().decode(errors="replace")[:400]
        try:
            txt = json.loads(txt)
        except Exception:
            pass
        return e.code, txt


def _overlap(a, b):
    inter = max(0.0, min(a[1], b[1]) - max(a[0], b[0]))
    return inter / max(1e-6, min(a[1] - a[0], b[1] - b[0]))


def _existing(bv):
    url = f"{API}?videoID={bv}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "ad-locate/1.0"}),
                                    timeout=20) as r:
            return json.loads(r.read().decode())
    except Exception:
        return []


def cmd_submit(args):
    seg = [float(args.start), float(args.end)]
    if seg[1] <= seg[0]:
        sys.exit("结束时间必须大于开始时间")
    ex = _existing(args.bv)
    dup = [s for s in ex if _overlap(seg, s["segment"]) > 0.6 and s.get("category") == args.category]
    if dup and not args.force:
        d = dup[0]
        print(json.dumps({"submitted": False, "reason": "库中已有高度重叠的片段，改投票更合适",
                          "existing": {"uuid": d["UUID"], "segment": d["segment"], "votes": d.get("votes", 0),
                                       "overlap": round(_overlap(seg, d["segment"]), 2)},
                          "hint": f"用 vote --uuid {d['UUID']} --type 1 点赞确认"}, ensure_ascii=False, indent=1))
        return 0
    payload = {
        "videoID": args.bv,
        "userID": _userid(args),
        "userAgent": args.agent,
        "videoDuration": float(args.duration),
        "segments": [{"segment": seg, "category": args.category, "actionType": "skip"}],
    }
    if args.cid:
        payload["cid"] = args.cid
    if args.dry_run:
        print(json.dumps({"dry_run": True, "would_post": dict(payload, userID="<hidden>")}, ensure_ascii=False, indent=1))
        return 0
    st, res = _post(API, payload)
    print(json.dumps({"http": st, "submitted": st in (200, 201), "response": res}, ensure_ascii=False, indent=1))
    return 0 if st in (200, 201) else 1


def cmd_vote(args):
    payload = {"UUID": args.uuid, "userID": _userid(args), "type": args.type}
    if args.dry_run:
        print(json.dumps({"dry_run": True, "would_post": dict(payload, userID="<hidden>")}, ensure_ascii=False))
        return 0
    st, res = _post(f"{API.rsplit('/', 1)[0]}/voteOnSponsorTime", payload)
    print(json.dumps({"http": st, "ok": st == 200, "response": res}, ensure_ascii=False, indent=1))
    return 0 if st == 200 else 1


def cmd_info(args):
    url = f"{API.rsplit('/', 1)[0]}/segmentInfo?UUID={args.uuid}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "ad-locate/1.0"}),
                                    timeout=20) as r:
            d = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        print(json.dumps({"error": f"HTTP {e.code}"}, ensure_ascii=False))
        return 1
    if isinstance(d, list):
        d = d[0] if d else {}
    keep = ("videoID", "startTime", "endTime", "votes", "locked", "views", "hidden", "shadowHidden",
            "reputation", "category", "userAgent", "UUID")
    print(json.dumps({k: d.get(k) for k in keep}, ensure_ascii=False, indent=1))
    return 0


# ─────────────────────────── cache（本地共享索引） ───────────────────────────
_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_MD = os.environ.get("AD_SEGMENTS_MD") or os.path.join(_REPO, "state", "ad-segments.md")


def cmd_cached(args):
    """先查本地共享索引 ad-segments.md（0 网络、0 token）。格式：日期|BV|起|止|产品|来源|票数|置信度|备注"""
    if not os.path.exists(CACHE_MD):
        print(json.dumps({"hit": False, "reason": f"索引文件不存在: {CACHE_MD}"}, ensure_ascii=False))
        return 0
    rows = []
    for line in open(CACHE_MD, encoding="utf-8"):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("|")
        if len(parts) < 8:
            continue
        if parts[1] != args.bv:
            continue
        rows.append({
            "date": parts[0], "bv": parts[1], "start": float(parts[2]), "end": float(parts[3]),
            "start_hms": fmt(float(parts[2])), "end_hms": fmt(float(parts[3])),
            "product": parts[4], "source": parts[5], "votes": parts[6], "confidence": parts[7],
            "note": "|".join(parts[8:]) if len(parts) > 8 else "",
        })
    if rows:
        print(json.dumps({"hit": True, "source": "本地索引 ad-segments.md", "segments": rows},
                         ensure_ascii=False, indent=1))
    else:
        print(json.dumps({"hit": False, "bv": args.bv, "reason": "本地索引无记录（继续查众包库）"},
                         ensure_ascii=False))
    return 0


def cmd_report(args):
    """打印标准结论 + 把一行记录追加到本地索引 state/ad-segments.md。"""
    import time as _t
    date = args.date or _t.strftime("%Y-%m-%d")
    if args.no_ad:
        start = end = -1.0
        product = "无"
    else:
        if args.start is None or args.end is None:
            sys.exit("需要 --start/--end，或用 --no-ad")
        start, end = float(args.start), float(args.end)
        if end <= start:
            sys.exit("--end 必须大于 --start")
        product = args.product or "-"

    def clean(s):
        return (s or "").replace("|", "/").replace("\n", " ").strip()

    product = clean(product) or "-"
    note = clean(args.note or "")
    conf = clean(args.confidence) or "中"
    source = clean(args.source) or "视觉复核"
    votes = str(args.votes if args.votes is not None else "0")

    if args.no_ad:
        print("广告段：无（全片未见广告）")
        print(f"依据：{note or '-'}")
        print(f"置信度：{conf}")
    else:
        print(f"广告段：{fmt(start)} – {fmt(end)}（约 {int(round(end - start))} 秒）")
        print(f"产品：{product}")
        print(f"依据：{note or '-'}")
        print(f"置信度：{conf}")

    line = f"{date}|{args.bv}|{int(round(start))}|{int(round(end))}|{product}|{source}|{votes}|{conf}|{note}"
    if args.dry_run:
        print(f"[dry-run] {line}")
        return 0

    rows = []
    if os.path.exists(CACHE_MD):
        for ln in open(CACHE_MD, encoding="utf-8"):
            s = ln.strip()
            if s and not s.startswith("#") and "|" in s:
                rows.append(s)
    if any(len(r.split("|")) > 1 and r.split("|")[1] == args.bv for r in rows) and not args.force:
        print(f"[report] 索引里已有 {args.bv} 的记录；要覆盖/追加请加 --force", file=sys.stderr)
        return 1

    os.makedirs(os.path.dirname(CACHE_MD) or ".", exist_ok=True)
    new_file = not os.path.exists(CACHE_MD)
    with open(CACHE_MD, "a", encoding="utf-8") as f:
        if new_file:
            f.write("# 本地广告片段索引\n"
                    "# 格式：日期|BV|起秒|止秒|产品|来源|票数|置信度|备注（无广告写 -1|-1）\n")
        f.write(line + "\n")
    log(f"[report] 已追加 → {CACHE_MD}")
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("cached", help="查本地共享索引（最快）")
    p.add_argument("--bv", required=True)
    p.set_defaults(func=cmd_cached)

    p = sub.add_parser("api", help="查众包库")
    p.add_argument("--bv", required=True)
    p.set_defaults(func=cmd_api)

    p = sub.add_parser("scan", help="本地扫描候选区间")
    p.add_argument("--video", required=True)
    p.add_argument("--danmaku")
    p.add_argument("--outdir", default=".")
    p.add_argument("--fps", type=float, default=1.0)
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("grid", help="生成接触表")
    p.add_argument("--frames", required=True)
    p.add_argument("--start", type=int, required=True)
    p.add_argument("--end", type=int, required=True)
    p.add_argument("--step", type=int, default=5)
    p.add_argument("--out", required=True)
    p.add_argument("--cols", type=int, default=6)
    p.add_argument("--scale", type=int, default=320)
    p.add_argument("--index-base", type=int, default=1, help="f_0001.jpg 对应第 0 秒=1，否则=0")
    p.set_defaults(func=cmd_grid)

    p = sub.add_parser("fetch", help="按 BV 下载素材：视频 + 弹幕 + meta.json")
    p.add_argument("--bv", required=True)
    p.add_argument("--outdir", default="work")
    p.add_argument("--ytdlp", default=None, help="yt-dlp 路径（默认 PATH 里的 yt-dlp / 环境变量 YTDLP）")
    p.add_argument("--no-video", action="store_true")
    p.add_argument("--no-danmaku", action="store_true")
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("report", help="打印标准结论 + 追加一行到本地索引")
    p.add_argument("--bv", required=True)
    p.add_argument("--start", type=float)
    p.add_argument("--end", type=float)
    p.add_argument("--product", default="-")
    p.add_argument("--confidence", default="中")
    p.add_argument("--source", default="视觉复核")
    p.add_argument("--votes", default="0")
    p.add_argument("--note", default="")
    p.add_argument("--evidence", dest="note", help="--note 的别名")
    p.add_argument("--no-ad", action="store_true")
    p.add_argument("--date", default=None, help="默认今天 YYYY-MM-DD")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("submit", help="提交新片段（库里没有时）")
    p.add_argument("--bv", required=True)
    p.add_argument("--start", type=float, required=True)
    p.add_argument("--end", type=float, required=True)
    p.add_argument("--duration", type=float, required=True, help="视频总时长（秒），服务器用它判换源")
    p.add_argument("--cid")
    p.add_argument("--category", default="sponsor")
    p.add_argument("--userid")
    p.add_argument("--agent", default="ad-locate 1.0")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true", help="已有重叠片段也硬提交（不建议）")
    p.set_defaults(func=cmd_submit)

    p = sub.add_parser("vote", help="给已有片段投票：1=赞 / 0=踩 / 20=撤销")
    p.add_argument("--uuid", required=True)
    p.add_argument("--type", type=int, default=1, choices=[0, 1, 20])
    p.add_argument("--userid")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_vote)

    p = sub.add_parser("info", help="查某个片段的当前状态（票数/隐藏/声誉）")
    p.add_argument("--uuid", required=True)
    p.set_defaults(func=cmd_info)

    a = ap.parse_args()
    sys.exit(a.func(a) or 0)


if __name__ == "__main__":
    main()
