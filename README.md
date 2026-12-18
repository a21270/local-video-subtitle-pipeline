# local-video-subtitle-pipeline

本地视频字幕流水线：**Whisper 多语种语音识别 → 本地 LLM 译成目标语言 → ffmpeg 烧录 / 封装字幕**。全程本地运行，不调用云端接口。

## 功能特点

- 自动检测语种，支持日语、英语、中文、韩语等混合片段（如「日语旁白 + 英语采访」）；
- 输出纯译文 SRT，或双语 SRT（上行原文、下行译文）；
- 可通过 `--source-lang` 指定识别源语言、`--target-lang` 指定译文目标语言；
- 源语言已是目标语言（如中译中）时，可用 `--no-translate` 跳过翻译阶段，不连翻译模型；
- 支持 ffmpeg 硬字幕烧录（压进画面）与 MKV 软字幕封装（可开关），原始视频保留不改。

## 环境要求

| 项 | 要求 |
|---|---|
| 操作系统 | Windows 64 位；CPU 即可运行（无独显亦可），建议可用内存 8GB 以上 |
| Python | 3.10+；脚本仅使用标准库，**无需 `pip install` 第三方包** |
| ffmpeg | full_build 构建，含 libx264、libass |
| ASR 后端 | CrispASR CPU 版（whisper.cpp 后端，直接读取 Whisper ggml 模型） |
| 翻译模型 | LM Studio 加载 Index-Translate 模型，Local Server 默认端口 `1234` |

## 目录结构

```
local-video-subtitle-pipeline/
├── README.md                  # 项目主页说明（本文件）
├── LICENSE                    # 许可证（MIT）
├── .gitignore
├── requirements.txt           # 纯标准库，无第三方依赖
├── video_multilang_to_zh_srt.py
├── docs/
│   └── 字幕流水线使用说明.md    # 详细部署、参数、语言代码、排错文档
└── examples/
    ├── sample.src.srt         # 原文识别样例
    └── sample.zh.srt          # 译文（双语）样例
```

## 快速开始

### 1. 放置工具与模型

按 [`docs/字幕流水线使用说明.md`](docs/字幕流水线使用说明.md) 安装 ffmpeg、CrispASR，并下载模型：

- Whisper 识别模型：Hugging Face 仓库 [`ggerganov/whisper.cpp`](https://huggingface.co/ggerganov/whisper.cpp/tree/main)，默认 `ggml-small.bin`；
- 翻译模型：Hugging Face 仓库 `IndexTeam/Index-Translate-2B-GGUF`（Q4_K_S / Q4_K_M + mmproj）；
- 仓库**不打包任何模型文件**，请自行下载后放到脚本顶部常量对应的目录。

### 2. 配置路径

脚本顶部常量可直接修改，也支持用同名环境变量覆盖：

| 常量 / 环境变量 | 说明 |
|---|---|
| `FFMPEG_DIR` / `FFMPEG_DIR` | ffmpeg 所在 bin 目录 |
| `CRISPAR_DIR` / `CRISPAR_DIR` | CrispASR 所在目录 |
| `WHISPER_DIR` / `WHISPER_DIR` | Whisper 模型目录 |
| `WHISPER_MODEL` / `WHISPER_MODEL` | Whisper 模型文件名，默认 `ggml-small.bin` |
| `VAD_MODEL` / `VAD_MODEL` | 语音切分 Silero VAD 文件路径 |
| `LM_STUDIO_URL` | 翻译服务地址，默认 `http://127.0.0.1:1234` |
| `LM_STUDIO_KEY` | 翻译服务密钥，本地占位 `lm-studio` |

### 3. 生成字幕 SRT

```powershell
# 自动检测源语言，译成中文，输出双语 SRT
python video_multilang_to_zh_srt.py "视频.mp4" --bilingual

# 指定源语言日语、目标语言英语
python video_multilang_to_zh_srt.py "日剧.mp4" --source-lang ja --target-lang en --bilingual

# 已有原文 SRT，只补翻译
python video_multilang_to_zh_srt.py "视频.src.srt" --from-srt --bilingual

# 中译中等无需翻译：直接保留原文，不调用翻译模型
python video_multilang_to_zh_srt.py "中文讲座.mp4" --no-translate
```

同目录产出：

| 文件 | 说明 |
|---|---|
| `{视频名}.src.srt` | Whisper 识别的原文中间稿 |
| `{视频名}.zh.srt` | 成品译文；其他目标语言用对应代码后缀（如 `.en.srt`） |

### 4. 把字幕加到视频

**软字幕（MKV，可开关，不重编码）**：

```powershell
ffmpeg -y -i "视频.mp4" -i "视频.zh.srt" -c copy -c:s copy "成品.mkv"
```

**硬字幕（烧录进画面，不可开关）**：

```powershell
ffmpeg -y -i "视频.mp4" `
  -vf "subtitles='D\:/路径/视频.zh.srt'" `
  -c:v libx264 -preset medium -crf 20 -c:a copy "成品.mp4"
```

> 字幕滤镜路径里盘符冒号要转义成 `\:`，反斜杠统一写成正斜杠。

## 命令行参数

| 参数 | 默认 | 说明 |
|---|---|---|
| `input` | 必填 | 视频路径，或配合 `--from-srt` 输入已有原文 SRT |
| `--source-lang` | `auto` | ASR 源语言代码；`auto` 自动检测，或固定 `en` / `ja` / `zh` / `ko` 等 |
| `--target-lang` | `zh` | 译文目标语言代码；默认中文 |
| `--from-srt` | 关 | 输入直接当作原文 SRT，跳过语音识别 |
| `--bilingual` | 关 | 输出双语：上行原文、下行译文 |
| `--no-translate`（别名 `--skip-translate`） | 关 | 跳过翻译阶段，直接保留原文，不调用翻译模型 |
| `--keep-wav` | 关 | 保留中间抽取的 wav，默认跑完删除 |

### 语言代码

`--source-lang` 与 `--target-lang` 使用下表代码（不区分大小写），完整对照表见 [`docs/字幕流水线使用说明.md`](docs/字幕流水线使用说明.md)：

| 代码 | 英文 | 中文 | 代码 | 英文 | 中文 |
|---|---|---|---|---|---|
| `auto` | Auto Detect | 自动检测 | `es` | Spanish | 西班牙语 |
| `zh` | Chinese | 中文 | `fr` | French | 法语 |
| `en` | English | 英语 | `de` | German | 德语 |
| `ja` | Japanese | 日语 | `ru` | Russian | 俄语 |
| `ko` | Korean | 韩语 | `th` | Thai | 泰语 |

## 已知限制

- 本地 2B 翻译模型能力有限，非中文目标语言建议先跑几条抽检质量；
- 无独显的 CPU 机器上，长视频识别与翻译速度有限，不要并发多条；
- 硬字幕已烧进像素，无法彻底还原，只能裁切或遮盖；
- Whisper 模型由 CrispASR 直接读取，**不会出现在 LM Studio 模型列表**，这是正常现象。

## 排错

常见问题（连接不上翻译服务、缺少模型文件、中文路径编码、内存不足等）见 [`docs/字幕流水线使用说明.md`](docs/字幕流水线使用说明.md) 第六节。

## 致谢与来源

- 语音识别：[`ggerganov/whisper.cpp`](https://huggingface.co/ggerganov/whisper.cpp)（Whisper 模型）
- 文本翻译：`IndexTeam/Index-Translate-2B-GGUF`
- 视频合成：ffmpeg（libx264 / libass）

各模型与工具遵循其上游许可证；本仓库代码采用 MIT 许可证。

## 许可证

[MIT](LICENSE)
