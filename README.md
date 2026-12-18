# bili-ad-locator

**找出 B 站视频里的广告/恰饭片段在第几秒。** 给一个 BV 号（或本地视频），输出起止时间、产品、置信度。

不靠人工拖动进度条：先用**弹幕关键词聚类 + 画面切点密度**圈出候选区间，再把候选区间的**抽帧接触表**交给视觉模型判定，最后用 2 秒步长收边界。

> 本项目是一份 **skill（可给 AI agent 用的操作手册）+ 一个辅助脚本**。脚本不调用任何大模型；「看懂画面」这一步由你自己接（任意能看图的模型都行）。

## 工作流

```
BV 号 / 本地视频
   │
   ├─ 0. 本地索引 state/ad-segments.md   ← 命中则直接返回（0 token）
   │
   ├─ 1. 视频 + 弹幕（yt-dlp / B 站 view & dm 接口）
   │
   ├─ 2. ad_locate.py scan
   │      弹幕广告词聚类（接广/广子/恰饭/金主…）
   │      画面切点密度（相邻帧灰度差 > 60 的帧数）
   │      「欢迎回来」时间点（广告结束的强证据）
   │      → 候选区间 top3
   │
   ├─ 3. ad_locate.py grid → 接触表（每格左上角烧秒数）
   │      → 交给视觉模型：哪些格是广告？起止秒？卖什么？
   │
   ├─ 4. （可选）--step 2 精抽，收边界 ±2 秒
   │
   └─ 5. 回写本地索引
```

## 快速开始

```bash
# 依赖：Python 3.9+、Pillow、ffmpeg（PATH 中，或设置 FFMPEG 环境变量）、yt-dlp
pip install pillow

# 0) 已知查过的视频：查本地索引
python scripts/ad_locate.py cached --bv BV1xxxxxxxxx

# 1) 一条命令下素材：view 接口取 cid → 弹幕（自动解压）→ yt-dlp 只下 P1 视频 → meta.json
python scripts/ad_locate.py fetch --bv BV1xxxxxxxxx --outdir work

# 2) 本地扫描
python scripts/ad_locate.py scan --video work/video.mp4 --danmaku work/danmaku.xml --outdir work

# 3) 接触表（每格左上角烧秒数）
python scripts/ad_locate.py grid --frames work/f1 --start 53 --end 127 --step 5 --index-base 0 --out work/grid_A.jpg

# 4) 把结论写回本地索引（打印标准四行 + 自动追加一行）
python scripts/ad_locate.py report --bv BV1xxxxxxxxx --start 59 --end 117 \
    --product "xxx" --confidence 高 --note "切点 70-120s + 弹幕「欢迎回来」117.5s"
#    无广告：report --bv BV1xxxxxxxxx --no-ad
```

把 `work/grid_A.jpg` 交给视觉模型，用 `SKILL.md` 里的提示词判一遍即可。

**注意 `--index-base 0`**：`ffmpeg fps=1` 输出的 `f_0001.jpg` 是第 0 秒；不加这个参数标注的秒数会整体早 1 秒。

## 输出长什么样

```
广告段：0:59 – 1:57（约 58 秒，占全片 19%）
产品：xxx
依据：切点密集 70-120s + 弹幕「恭喜接广」69.9s + 「欢迎回来」117.5s
置信度：视觉复核一致（±2s）
```

## 接到你的 agent

本仓库本身就是一份 [Agent Skills](https://agentskills.io) 格式的 skill（`SKILL.md` + `scripts/`），放进对应目录即可：

| Agent | 放哪里 |
|---|---|
| Claude Code | 个人：`~/.claude/skills/video-ad-locator/`；项目：`.claude/skills/video-ad-locator/` |
| Hermes | `%LOCALAPPDATA%\hermes\skills\video-ad-locator\`（Windows） |
| DeepSeek Harness (DSH) | 没有 skill 注册表——让它直接读 `SKILL.md` 的路径即可 |

Claude Code 里可以用 `/video-ad-locator` 手动调，或靠 description 自动触发；脚本路径用 `${CLAUDE_SKILL_DIR}/scripts/ad_locate.py`。

## 这个项目里有什么

| 文件 | 说明 |
|---|---|
| `SKILL.md` | **核心**：完整操作手册（含 20 条实测踩过的坑），可直接当 agent skill 使用 |
| `scripts/ad_locate.py` | 纯标准库 + Pillow：`cached` / `api`（已停服）/ `fetch` / `scan` / `grid` / `report` / `submit` / `vote` / `info`；ffmpeg 写盘失败时自动改走管道落盘 |
| `state/ad-segments.example.md` | 本地索引格式模板（复制为 `ad-segments.md` 使用；真记录请勿提交） |

## 已知边界

- **众包库已停服**：`bsbsb.top`（上游 BilibiliSponsorBlock）2026-12 停止维护，`api` 子命令仅保留作探测，会输出 `api_down: true`。
- **软广没有硬边界**：一句口播植入只能给区间，置信度要降。
- **弹幕可能没有任何广告词**：这时靠切点密度，仍是候选不是结论。
- 「无强候选」≠「无广告」：要按 SKILL.md 的兜底流程全片粗扫后才能下「未见广告」的结论。

## 许可 & 免责

- MIT License
- 只做本地分析：下载的视频与判定结果请勿二次分发；自动结果对外使用前请人工复核。
