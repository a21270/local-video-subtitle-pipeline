# -*- coding: utf-8 -*-
"""
多语种语音 -> 字幕 SRT（两段式本地流水线，Whisper 后端）

适用：源语音是一种或多种语言（如日语旁白 + 英语采访）的混合片段。
  ① CrispASR Whisper（multilingual）按指定/自动语种识别，输出带时间戳的原文 SRT；
  ② 本地 Index-Translate 逐条译成目标语言（默认中文）；
  ③ 产出译文 SRT，可选保留原文行做双语。

流程：
  视频 -> ffmpeg 抽 16k 单声道 wav -> Whisper 识别（-l auto 或指定语种）出原文 SRT
       -> 逐条 Index-Translate 译成目标语言 -> 译文 / 双语 SRT

用法：
  python video_multilang_to_zh_srt.py "视频.mp4"
  python video_multilang_to_zh_srt.py "视频.mp4" --bilingual
  python video_multilang_to_zh_srt.py "视频.mp4" --source-lang ja --target-lang en
  python video_multilang_to_zh_srt.py "视频.src.srt" --from-srt   # 已有原文 SRT，只做翻译
  python video_multilang_to_zh_srt.py "视频.mp4" --no-translate    # 中译中等无需翻译：直接保留原文，不调用翻译模型

依赖：本机 ffmpeg、CrispASR（Whisper 多语种 GGUF + Silero VAD）、
      LM Studio Local Server(1234) 已加载 Index-Translate 模型。
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

# ---- 工具与模型路径（首次使用先把占位路径换成本机实际目录，或用同名环境变量覆盖）----
FFMPEG_DIR = os.environ.get("FFMPEG_DIR", r"<ffmpeg 目录>\bin")
CRISPAR_DIR = os.environ.get("CRISPAR_DIR", r"<crispasr 目录>")
WHISPER_DIR = os.environ.get("WHISPER_DIR", r"C:\Users\<用户>\.lmstudio\models\Whisper")
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "ggml-small.bin")
VAD_MODEL = os.environ.get("VAD_MODEL", r"C:\Users\<用户>\.lmstudio\models\CrispASR\index-echo-q8\ggml-silero-v6.2.0.bin")
SOURCE_LANG = os.environ.get("SOURCE_LANG", "auto")   # auto 自动检测；也可固定 ja / en / zh 等（见文档语言对照表）
TARGET_LANG = os.environ.get("TARGET_LANG", "zh")     # 译文目标语言，默认中文 zh

# 语言代码 -> 可读名称（目标语言用；未收录的代码直接用代码本身）
TARGET_LANG_NAMES = {
    "zh": "中文", "en": "英语", "ja": "日语", "ko": "韩语", "es": "西班牙语",
    "fr": "法语", "de": "德语", "it": "意大利语", "pt": "葡萄牙语", "ru": "俄语",
    "ar": "阿拉伯语", "th": "泰语", "vi": "越南语", "id": "印尼语", "nl": "荷兰语",
    "tr": "土耳其语", "pl": "波兰语", "uk": "乌克兰语", "hi": "印地语",
}

# ---- LM Studio 翻译模型 ----
BASE_URL = os.environ.get("LM_STUDIO_URL", "http://127.0.0.1:1234")
API_KEY = os.environ.get("LM_STUDIO_KEY", "lm-studio")
TRANSLATE_MODEL = ""          # 留空自动选翻译模型
TEMPERATURE = 0.2
MAX_TOKENS = 1024
RETRY_TIMES = 3
RETRY_INTERVAL = 2
EXCLUDE_KEYWORDS = ("embed", "nomic", "bge", "gte", "e5", "m3e",
                    "paddle", "ocr", "vlm", "vision", "mmproj", "clip",
                    "echo", "reazon", "whisper")
TRANSLATE_KEYWORDS = ("translate", "index", "nailong")

KANJI_RE = re.compile(r"[一-龥]")
KANA_RE = re.compile(r"[ぁ-んァ-ヶ]")
JA_SCRIPT_RE = re.compile(r"[ぁ-んァ-ヶ一-龯]")
# 英/日纯语气词、应答词（去标点后比对）
FILLERS = {"", "um", "uh", "yeah", "yes", "okay", "ok", "well", "ah", "hmm",
           "huh", "youknow", "so", "erm", "mmm", "hmmhuh",
           "あのう", "あの", "ええと", "えーと", "えっと", "うーん", "うん",
           "はい", "あー", "あっ", "ねえ", "ん", "その", "まあ", "ええ",
           "いや", "そう", "そうか", "へえ", "おお", "わあ", "ちょっと"}


def ffmpeg_exe() -> str:
    return os.path.join(FFMPEG_DIR, "ffmpeg.exe")


def crispasr_exe() -> str:
    return os.path.join(CRISPAR_DIR, "crispasr.exe")


def run(cmd: list[str], step: str) -> None:
    print(f"\n>>> [{step}] " + " ".join(f'"{c}"' if " " in c else c for c in cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.stdout.strip():
        print(proc.stdout.strip())
    if proc.returncode != 0:
        if proc.stderr.strip():
            print(proc.stderr.strip(), file=sys.stderr)
        raise SystemExit(f"[{step}] 失败，退出码 {proc.returncode}")


# ---------------- SRT 解析 / 写回 ----------------

class Cue:
    def __init__(self, idx: int, start: str, end: str, transcript: str):
        self.idx = idx
        self.start = start
        self.end = end
        self.source = clean_text(transcript.strip())
        self.translation = ""
        self.lang = "ja" if JA_SCRIPT_RE.search(self.source) else "latin"

    @property
    def is_filler(self) -> bool:
        t = re.sub(r"[\s,.!?;:'\"・、。？！-]", "", self.source.lower())
        return t in FILLERS


def clean_text(t: str) -> str:
    t = t.strip()
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"([、。!?！？])\1+", r"\1", t)
    return t.strip(" 、。")


def parse_srt(path: str) -> list[Cue]:
    with open(path, "r", encoding="utf-8-sig") as f:
        raw = f.read()
    blocks = re.split(r"\r?\n\r?\n", raw.strip())
    cues: list[Cue] = []
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        time_line = next((ln for ln in lines if "-->" in ln), None)
        if not time_line:
            continue
        m = re.match(r"(\S+)\s*-->\s*(\S+)", time_line)
        text_lines = [ln for ln in lines if ln != time_line and not re.fullmatch(r"\d+", ln)]
        transcript = " ".join(text_lines) if text_lines else ""
        cues.append(Cue(len(cues) + 1, m.group(1), m.group(2), transcript))
    return cues


def _to_sec(t: str) -> float:
    h, m, rest = t.split(":")
    s, ms = rest.split(",")
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms) / 1000


def merge_cues(cues: list[Cue], max_chars: int = 180, max_seconds: float = 8.0) -> list[Cue]:
    """把未说完的相邻短句合并成一句；按字数/时长上限切分，避免并成超长字幕。"""
    out: list[Cue] = []
    buf: list[Cue] = []

    def flush(group: list[Cue]) -> None:
        if not group:
            return
        src = clean_text(" ".join(x.source for x in group))
        out.append(Cue(len(out) + 1, group[0].start, group[-1].end, src))

    for c in cues:
        if buf:
            joined = " ".join(x.source for x in buf)
            span = _to_sec(c.end) - _to_sec(buf[0].start)
            # 跨语种（日语/拉丁语）不合并；字数或超时长也先断开
            if (c.lang != buf[-1].lang or len(joined) + len(c.source) > max_chars
                    or span > max_seconds):
                flush(buf)
                buf = []
        buf.append(c)
    flush(buf)
    return out


def write_srt(path: str, cues: list[Cue], bilingual: bool) -> None:
    with open(path, "w", encoding="utf-8") as f:
        for i, c in enumerate(cues, start=1):
            f.write(f"{i}\n{c.start} --> {c.end}\n")
            if bilingual and c.source:
                f.write(f"{c.source}\n")
            f.write(f"{c.translation}\n\n")
    print(f"[字幕] {path}（{len(cues)} 条）")


# ---------------- LM Studio 翻译 ----------------

def _post_json(path: str, payload: dict, timeout: int = 120) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        f"{BASE_URL}{path}", data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {API_KEY}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"无法连接 {BASE_URL}：{e.reason}") from e


def resolve_model() -> str:
    if TRANSLATE_MODEL:
        return TRANSLATE_MODEL
    req = urllib.request.Request(f"{BASE_URL}/v1/models",
                                 headers={"Authorization": f"Bearer {API_KEY}"})
    with urllib.request.urlopen(req, timeout=5) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    ids = [x["id"] for x in payload.get("data", [])]
    candidates = [m for m in ids if not any(k in m.lower() for k in EXCLUDE_KEYWORDS)]
    preferred = [m for m in candidates if any(k in m.lower() for k in TRANSLATE_KEYWORDS)]
    chosen = (preferred or candidates or ids)[0]
    print(f"[信息] 可用模型：{', '.join(ids)}")
    print(f"[信息] 选定翻译模型：{chosen}")
    return chosen


def validate_translation(content: str, target_lang: str) -> None:
    """按目标语言校验译文是否真的翻过去了；不通过则抛异常触发重试。"""
    if target_lang == "zh":
        if not KANJI_RE.search(content):
            raise RuntimeError("译文未出现汉字，疑似未翻译")
        if KANA_RE.search(content):
            raise RuntimeError("译文残留日文假名，疑似未翻译完")
    elif target_lang == "ja":
        if not (KANA_RE.search(content) or KANJI_RE.search(content)):
            raise RuntimeError("译文未出现日文假名/汉字，疑似未翻译")
    # 其他语种只要求非空，脚本侧不做字符级强校验，避免误杀


def translate_text(model: str, src: str, target_lang: str) -> str:
    target_name = TARGET_LANG_NAMES.get(target_lang, target_lang)
    prompt = (
        f"请将以下台词翻译成通顺自然的{target_name}。\n"
        "要求：\n"
        "1. 只输出译文，不要解释、不要补充说明、不要 Markdown 代码块；\n"
        "2. 保留人名、品牌名、专有名词、数字和语气；\n"
        "3. 币种按原意保留（美元/日元等），禁止折成其他币种；\n"
        "4. 餐饮语境的「チップ / tip」指小费（不是芯片）；「フロア」指楼层；\n"
        "5. 译文简洁，适合作为视频字幕。\n\n"
        f"原文：\n{src}"
    )
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": TEMPERATURE,
        "max_tokens": MAX_TOKENS,
    }
    last_err: Exception | None = None
    for attempt in range(1, RETRY_TIMES + 1):
        try:
            data = _post_json("/v1/chat/completions", payload)
            choices = data.get("choices")
            if not choices:
                raise RuntimeError(json.dumps(data.get("error", "无 choices"), ensure_ascii=False))
            content = (choices[0].get("message", {}) or {}).get("content")
            if content is None or not content.strip():
                raise RuntimeError("模型返回为空")
            content = content.strip()
            validate_translation(content, target_lang)
            return content
        except Exception as e:
            last_err = e
            print(f"  [重试 {attempt}/{RETRY_TIMES}] {e}")
            time.sleep(RETRY_INTERVAL)
    raise RuntimeError(f"翻译连续 {RETRY_TIMES} 次失败：{last_err}")


# ---------------- 主流程 ----------------

def extract_wav(video: str, wav: str) -> None:
    run([ffmpeg_exe(), "-y", "-i", video, "-ar", "16000", "-ac", "1",
         "-c:a", "pcm_s16le", wav], "抽音频 16k 单声道")


def whisper_asr(wav: str, src_srt: str, source_lang: str) -> None:
    model = os.path.join(WHISPER_DIR, WHISPER_MODEL)
    vad = VAD_MODEL
    for p in (model, vad):
        if not os.path.exists(p):
            raise SystemExit(f"缺少模型文件：{p}")
    base = src_srt[:-4] if src_srt.lower().endswith(".srt") else src_srt
    run([crispasr_exe(), "--backend", "whisper", "-m", model, "-f", wav,
         "-l", source_lang, "--vad", "-vm", vad, "-t", "4",
         "-osrt", "-of", base], "Whisper 识别（语种：%s）" % source_lang)


def main() -> None:
    ap = argparse.ArgumentParser(description="多语种语音 -> 字幕 SRT（Whisper 两段式本地）")
    ap.add_argument("input", help="输入视频 mp4/mkv，或已有原文 SRT（配合 --from-srt）")
    ap.add_argument("--from-srt", action="store_true", help="输入直接当作原文 SRT，跳过语音识别")
    ap.add_argument("--source-lang", default=SOURCE_LANG,
                    help="ASR 源语言代码：auto 自动检测（默认），或固定 en/ja/zh/ko/es 等，见文档语言对照表")
    ap.add_argument("--target-lang", default=TARGET_LANG,
                    help="译文目标语言代码，默认 zh 中文；可选 en/ja/ko/es/fr/de 等，见文档语言对照表")
    ap.add_argument("--bilingual", action="store_true", help="输出双语：上行原文、下行译文（默认仅译文）")
    ap.add_argument("--no-translate", "--skip-translate", action="store_true",
                    help="跳过第三阶段翻译：源语言已是目标语言（如中译中），直接保留原文作为字幕，不调用 LM Studio 翻译模型")
    ap.add_argument("--keep-wav", action="store_true", help="保留中间 wav")
    args = ap.parse_args()

    source_lang = args.source_lang.strip().lower()
    target_lang = args.target_lang.strip().lower()
    target_name = TARGET_LANG_NAMES.get(target_lang, target_lang)

    in_path = os.path.abspath(args.input)
    if not os.path.exists(in_path):
        raise SystemExit(f"文件不存在：{in_path}")

    workdir = os.path.dirname(in_path)
    stem = os.path.splitext(os.path.basename(in_path))[0]
    if stem.lower().endswith((".src", ".whisper")):
        stem = stem.rsplit(".", 1)[0]

    if args.from_srt:
        src_srt = in_path
    else:
        wav = os.path.join(workdir, f"{stem}.16k.wav")
        src_srt = os.path.join(workdir, f"{stem}.src.srt")
        extract_wav(in_path, wav)
        whisper_asr(wav, src_srt, source_lang)
        if not args.keep_wav and os.path.exists(wav):
            os.remove(wav)

    cues = [c for c in parse_srt(src_srt) if not c.is_filler]
    cues = merge_cues(cues)
    if not cues:
        raise SystemExit("原文 SRT 未解析到任何有效字幕条")

    if args.no_translate:
        # 源语言已是目标语言（如中译中）：跳过翻译，直接保留原文
        print(f"\n共 {len(cues)} 条有效台词（已剔除语气词），--no-translate 跳过翻译阶段，直接保留原文……")
        for i, c in enumerate(cues, start=1):
            c.translation = c.source
            print(f"  [{i}/{len(cues)}] {c.source}")
    else:
        print(f"\n共 {len(cues)} 条有效台词（已剔除语气词），开始翻译为{target_name}……")
        model = resolve_model()
        for i, c in enumerate(cues, start=1):
            print(f"  [{i}/{len(cues)}] {c.source}")
            c.translation = translate_text(model, c.source, target_lang)
            print(f"      -> {c.translation}")

    suffix = "zh" if target_lang == "zh" else target_lang
    out_srt = os.path.join(workdir, f"{stem}.{suffix}.srt")
    write_srt(out_srt, cues, args.bilingual)


if __name__ == "__main__":
    main()
