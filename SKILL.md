---
name: video-ad-locator
description: "Use when you need to find where the ad/sponsor segment is in a Bilibili video (BV号). Local index → danmaku+cut scan → contact-sheet + vision → boundary refine."
version: 2.0.0
license: MIT
platforms: [windows, linux, macos]
metadata:
  tags: [video, bilibili, advertisement, vision, sponsorblock]
  hermes:
    tags: [video, bilibili, advertisement, vision, sponsorblock]
  dsh:
    tags: [video, bilibili, advertisement, vision, sponsorblock]
---

# Bilibili 视频广告片段定位

输入一个 B 站 BV 号（或本地视频），输出：**广告在第几分几秒到几分几秒、是什么产品、置信度**。

脚本：`scripts/ad_locate.py`（下称 `<scripts>`）

## 三条通道，永远先走便宜的那条

| 顺序 | 手段 | 成本 | 何时用 |
|---|---|---|---|
| ① | 本地索引 `state/ad-segments.md` | 0 网络 0 token | **每次都先查** |
| ② | BilibiliSponsorBlock 众包库 `bsbsb.top` | — | ❌ 2026-12 起服务端已下线，命令仅保留作探测 |
| ③ | 本地抽帧 + 接触表 + 视觉模型 | ~1 万 token/条 | ① 未命中即直接走这条 |

> **② 已停服**：上游仓库 `hanydd/BilibiliSponsorBlock` 于 2026-12-04 公告停止维护并下架。
> `bsbsb.top/api/*` 现在返回 nginx 的 HTML 404。旧代码会把 nginx 404 当成「库中无条目」，
> 造成「服务挂了」被读成「这视频没广告」的假阴性——现在 `api` 会输出 `"api_down": true` 且退出码 1。
> 看到 `api_down: true` 就直接走通道 ③，别重试。

## 步骤 0：查本地索引（必做）

```bash
python <scripts>/ad_locate.py cached --bv BV1xxxxxxxxx
```

读 `state/ad-segments.md`。命中直接报，不再抽帧。

**定位完必须回写索引**（只追加不覆盖，格式 `日期|BV|起|止|产品|来源|票数|置信度|备注`），
否则下次还得重跑。仓库里只带 `state/ad-segments.example.md` 模板，自己的记录请写到 `ad-segments.md`（已被 .gitignore 忽略）。

## 步骤 1：准备素材（视频 + 弹幕）

先确认手头有没有现成素材（`work/video.mp4`、`work/f1/` 抽帧）——直接复用，别重复下载。

> **一条命令**：`python <scripts>/ad_locate.py fetch --bv <BV> --outdir work`
> 会做完：view 接口取 `cid/title/duration` → 下弹幕并自动解压（`work/danmaku.xml`）→ `yt-dlp --no-playlist` 只下 P1 视频（`work/video.mp4`）→ 写 `work/meta.json`。
> 分 P 视频默认只取 P1；`--no-video` / `--no-danmaku` 可跳过对应部分。下面的手动命令供没有 yt-dlp 或想自己控参数时用。

- 视频：`yt-dlp -f 'bv*[height<=720]+ba' --merge-output-format mp4 -o "work/video.%(ext)s" "https://www.bilibili.com/video/<BV>/"`
  - 未登录最高通常只有 480P——抽帧够用，不必为画质折腾登录
- 弹幕：`https://api.bilibili.com/x/v1/dm/list.so?oid=<cid>`
  - `<cid>` 从 `https://api.bilibili.com/x/web-interface/view?bvid=<BV>` 取
  - 返回的是**压缩二进制**（不是 XML 文本）；压缩方式变过，稳妥写法是依次 `zlib.decompress(raw, 15 / -15 / 31 / 47)` 试
- 抽帧（`scan` 会自动做，也可以自己来）：`ffmpeg -i video.mp4 -vf fps=1,scale=320:-1 -q:v 3 f1/f_%04d.jpg`
  - `f_0001.jpg` 是第 0 秒

## 步骤 2：本地扫描出候选区间

```bash
python <scripts>/ad_locate.py scan \
  --video work/video.mp4 --danmaku work/danmaku.xml --outdir work
```

输出：
- 画面切点密集区（广告常是快切）
- 弹幕广告关键词聚类（接广 / 广子 / 恰饭 / 金主 / 链接 …）
- 「欢迎回来」时间点（广告结束的强证据）
- 候选区间 top3（已合并重叠）

弹幕缺失也能跑，只是粗一些。

## 步骤 3：接触表 + 视觉判定

```bash
python <scripts>/ad_locate.py grid --frames work/f1 --start 53 --end 127 \
  --step 5 --out work/grid_A.jpg --index-base 0
```

- 每格左上角已烧秒数（视觉模型才能对齐时间线）
- 一次不超过 18 格（6 列 × 3 行）
- ⚠️ **一定加 `--index-base 0`**：`f_0001.jpg` 对应第 0 秒；默认 `--index-base 1` 会把标注秒数整体早 1 秒

把接触表交给任意能看图的模型，提示词：

```
这是B站视频按秒抽帧的拼图，每格左上角标了秒数（按行从左到右递增）。
逐格描述画面与能看清的所有文字（不确定的标「可能读错」）。
判断哪些格子属于「广告/恰饭/推广」（商品图、产品卖点、检测报告、促销文案、二维码、赞助口播），
哪些属于正常节目内容。最后给出：广告从哪一秒开始、到哪一秒结束、卖的是什么、你的依据。
```

## 步骤 4：收边界（粗判不够用时）

对起点/终点附近再跑 `grid --step 2`，一轮收 ±2 秒，1-2 轮足矣，别无限细化。

## 步骤 5：输出格式

```
广告段：0:59 – 1:57（约 58 秒，占全片 19%）
产品：xxx（品类）
依据：切点密集 70-120s + 弹幕「恭喜接广」69.9s + 「欢迎回来」117.5s
置信度：视觉复核一致（±2s）
```

## 步骤 6：回写索引

```bash
# 打印标准结论（步骤 5 那四行）并自动追加一行到 state/ad-segments.md
python <scripts>/ad_locate.py report --bv <BV> --start 59 --end 117 \
  --product "xxx" --confidence 高 --note "切点 70-120s + 弹幕「欢迎回来」117.5s"

# 无广告
python <scripts>/ad_locate.py report --bv <BV> --no-ad --note "全片粗扫未见"

# 只预览不写：--dry-run；同 BV 已存在时默认拒绝，要强制追加用 --force
```

格式：`日期|BV|起|止|产品|来源|票数|置信度|备注`（无广告起止写 `-1|-1`）。

## Pitfalls（实测踩出来的）

1. **弹幕密度空洞不能单独当判据**：广告开头观众狂刷「？？？」，密度反而高。
2. **关键词要用口语变体**：观众说的是「接广」「广子」，只搜「广告/恰饭/推广」几乎零命中。
3. **别指望静态卡片检测**：现代广告是动画快切，没有长静止帧。
4. **单条关键词是噪声**：聚类里 ≥2 条才算候选。
5. **软广没有硬边界**：口播植入只有一句「感谢 XX」，只能给区间，要降置信度。
6. **广告不只在片头片尾**：实测有在 17% 中段的，扫描必须覆盖全片。
7. **API 返回 HTML 404 = 服务挂了**，不是「没有条目」；`api_down: true` 要当故障处理。
8. **无条目时 HTTP 是 200 不是 404，body 是 `[]`**：判断命中要看空数组，别看状态码。
9. **第 2 个候选常是噪声**：无台词快切段也会进候选；低成本否掉即可。
10. **先报告再细化**：粗区间（±5s）就能回答「广告在哪」，精修是可选项。
11. **弹幕可能一条广告词都没有**：切点密度仍能给出正确候选——弹幕是加速器不是必需品。
12. **ffmpeg 可能无法创建文件**（`Permission denied`，换盘也一样）：
    绕法是用管道 `-f image2pipe -vcodec mjpeg -` 输出，由 Python 按 `FFD9` 切开写盘。
13. **votes=0 不等于错**：0 票的条目和视觉复核也可能吻合；票数只决定要不要复核。
14. **cookie 是 Netscape 格式（制表符 7 列）**，不是 `k=v` 串：不能直接塞进 `Cookie:` 头。
15. **无人值守环境（如 cron）里 `python -c` 可能被安全策略拦**：写成临时 .py 文件再跑。
16. **弹幕压缩方式变过**：早期 `zlib.decompress(raw, 15)`，后来变成 raw deflate（`-15`）——按 15 / -15 / 31 / 47 依次试。
17. **空间页/列表页会撞登录墙**：已知 BVID 时直接用 `view` 接口取 title / duration / cid / pubdate。
18. **未登录只给 480P**：抽帧到 320–640px 够用，别为画质折腾登录；也别加 `+ba` 合并（合并还会踩 ffmpeg 写盘坑）。
19. **`scan` 的「无强候选」不要直接当结论**：口播/气象类视频本来没有广告式快切；
    要按兜底走全片粗扫（12s）→ 6s 细扫 → 切点最密区 2s 精抽，三轮都干净才能写「无广告」，
    并在索引里用 `-1|-1` 表示无广告。
20. **多 P 视频必须 `--no-playlist`**：否则 yt-dlp 会把整组 P 都下一遍、文件名还互相覆盖；
    且 view 接口的 `duration` 是多 P 之和，单 P 时长看 `pages[i].duration`。

## 接入到不同的 agent

本仓库本身就是一份 **Agent Skill**（[Agent Skills](https://agentskills.io) 格式：`SKILL.md` + `scripts/`）。
任何能读文件、能跑命令的 agent 都能用；放进各自的 skill 目录即可被自动发现。

| Agent | 放哪里 | 怎么用 |
|---|---|---|
| **Claude Code** | 个人：`~/.claude/skills/video-ad-locator/`（Windows 上是 `C:\Users\<你>\.claude\skills\...`）；项目：`.claude/skills/video-ad-locator/`（提交到仓库全员共享） | 按 `description` 自动触发，或 `/video-ad-locator` 手动调；引用脚本用 `${CLAUDE_SKILL_DIR}/scripts/ad_locate.py` |
| **Hermes** | `%LOCALAPPDATA%\hermes\skills\video-ad-locator\`（Windows） | 同上，自动触发 |
| **DeepSeek Harness (DSH)** | 不需要注册表 —— 让 agent 直接 `read` 本目录的 `SKILL.md` | 在任务里写「先读 `<路径>/SKILL.md` 再执行」 |
| 其他 agent | 把 `SKILL.md` 放进它的 rules/instructions，或直接让它读 | — |

> 本仓库的脚本不依赖工作目录（`ad_locate.py` 用相对自身位置找 `state/`），放在哪都能跑。

## 依赖

- Python 3.9+，`Pillow`
- `ffmpeg`（可见于 PATH，或用环境变量 `FFMPEG` 指定完整路径）
- `yt-dlp`（下载视频用）
- 一个能看图的模型 / vision 工具

## 免责

只做本地分析：下载的视频与判定结果请勿二次分发。
自动定位结果仅供参考，对外使用前请人工复核。
